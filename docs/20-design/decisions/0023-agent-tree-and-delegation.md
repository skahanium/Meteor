# ADR-0023：智能体树、委派、回传与 inbox

> 状态：已定稿（M7-16 收尾定稿）
> 日期：2026-12-26（2026-12-29 定稿：M7-3～M7-9 的落地、M7-15 的实验结论与推翻条件已并入；
> 委派 / 写隔离 / 审批 / 取消四张矩阵见 `docs/30-guide/testing.md` 的「M7 四张矩阵」）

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
`has_pending(agent)`）——M7-6 时 **289 行**；M7-11 换共享审批锁再 +1 行导入，现 **290 行**（`< 291`）。`context/marks.py` / `context/assembler.py`：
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
- 回传三段比只回结论贵（**M7-15 估算**：父输入只多 +1.8%～+2.7%，见"实验回答了什么"）；
  "依据"的口径与 12 条上限**仍未校准**（实验里最多 8 条，没触到上限）；
- 树级快照与单节点快照要保持同步（两份投影）；
- 委派工具的描述变长（工具说明书每轮都要重付成本）。

## 局限

- **委派不总是划算**：较新较强的模型上，多智能体常常打平或输给优化过的单智能体
  （成本最多低 3 倍）。Meteor 提供能力 + 劝阻滥用，不保证委派更好；
- **交接税未经真实后端验证**：M7-15 的实验只测了框架侧的 token 成本（见"实验回答了什么"），
  完成率 / 遵循率要真实模型；
- 树级预算只能"自上而下分配 + 自下而上汇总"，不能共享一个账本；
- 跨会话委派不在范围内；
- **恢复不重放日志没记的边界细节**（M7-9）：子智能体的预算、工具白名单与只读档位不在
  日志里，恢复时沿用父的；只有名字 / 模型 / 深度额度（`agent_spawned`）与写隔离档位
  （`worktree` 事件）能从日志重建。直接恢复子智能体并显式传判定器时，只有该子树有判定器，
  根与兄弟节点只是血缘脚手架——要让整棵树都有判定器，请以根为目标传入根的判定器；

## 实验回答了什么（M7-15，2026-12-29）

脚本 `src/meteor/testing/delegation_experiment.py`（`--all` / `--cell` / `--task` / `--json`，
每格**独立目录 + 独立模型桩**，跑前清掉该格目录残留），契约测试
`tests/test_m7_delegation_experiment.py`（28 例）。矩阵：**A** = 委派 + 三段回传、
**B** = 委派 + 只回结果、**C** = 直做 + 只写结果、**D** = 直做 + 父自己写三段
（用同一套 `collect_evidence` / `collect_changes` / `format_return` 从父自己的事件算出来）。
任务：**T1** 读 8 份材料写总结、**T2** 改文件并自跑测试、**T3** 两件独立的事并行。

**口径（重要）**：**token 一律是估算，不是实测**——`usage`（prompt / cached / cache_creation /
completion）是模型桩按前缀模拟的账本，而它本身就是 `estimate_tokens`（**4 字符 1 token**）
算出来的（`testing/scripted.py::estimate_step_usage`），**只用于比较，不报绝对成本**；
**实测**的只有量出来的量：字节数、消息条数、请求次数、派生次数、隔离是否成立。
下表来自 `pdm run python -m meteor.testing.delegation_experiment --all`
（**默认根 `/tmp/meteor-m7-delegation`**——工作区路径进系统提示，换根目录数字会整体平移；
2026-12-30 复测：结项后审查把 `register_tool` 的说明书写长了，每个请求的工具前缀多了约 70 tok，
整表随之上移，结论与区间不变）。

| 任务 | 父输入 tok（A / C） | 树输入合计 tok（A / C） | 总量多付 | 树**未命中** tok（A / C） | 未命中多付 | 父末次请求（A / C） | 回传 A / B |
|---|---|---|---|---|---|---|---|
| T1 | 3985 / 9001 | 13070 / 9001 | +4069（+45.2%） | 6206 / 4097 | +2109（+51.5%） | 3 条 454 字 / 11 条 7134 字 | 577 B / 122 B |
| T2 | 3948 / 5942 | 10009 / 5942 | +4067（+68.4%） | 4167 / 2065 | +2102（+101.8%） | 3 条 328 字 / 5 条 78 字 | 325 B / 55 B |
| T3 | 4053 / 8998 | 13969 / 8998 | +4971（+55.2%） | 8200 / 4094 | +4106（+100.3%） | 4 条 485 字 / 11 条 7137 字 | 583 B / 81 B |

- **Q-A 交接税**：委派把**父**的输入 token 降了 34%～56%，但**整棵树**多付 4067～4971 tok
  （总量口径 **+45%～+68%**；按**未命中**口径 **+52%～+102%**——只看总量会低估委派的代价，
  ADR-0014 的教训）。多出来的部分是「**子侧全部输入 − 父侧省下的输入**」：子要自己付一遍
  系统提示 + 工具说明书前缀 + 它读的材料（T1 的子输入 8980 tok），父则少读 8 份材料、
  少一次往返（省下 4981 tok）。**父的固定前缀在直做格反而付得更多次**（3 次请求 vs 2 次）——
  "委派贵"贵在多了一整个子上下文，不在父侧重复。模型往返也从 3 次变成 5～6 次
  （父 2 + 子 3～4）。
- **Q-B 上下文隔离是否真省 token**：**省父的上下文，不省总量**。父末次请求从 11 条 / 7.1k 字
  降到 3～4 条 / 0.3～0.5k 字（T1 / T3，字符 −93%）；**6 个委派格**的父请求里都没有子读到的
  材料（直做格没有"隔离"这回事，脚本把它的 `isolation_ok` 记成 `None`，不是恒真的 true）。
  反例是 **T2**：直做的父上下文本来就只有 78 字，委派反而带回 328 字的三段回传——
  **不读很多材料时，隔离没有可省的东西**。按核心立场：委派的价值是上下文隔离与并行，
  不是省 token；工具说明书继续劝阻滥用。
- **Q-C 回传格式开销**：A 与 B 只差回传格式——父输入只多 69～106 tok（**+1.8%～+2.7%**，
  **差异 < 20%，无显著差异**），回传体积 325～583 B 对 55～122 B（估算 77～114 tok 对
  8～11 tok）。D 与 C（父自己写三段）父输入**完全相同**，差只落在输出：+46～+95 tok
  （+33%～+35%）——直做时三段是最后一条回复，不再回灌自己的上下文。
  **决定：保留三段**——它买的是"可核对的依据 + 改动清单"，在委派路径上只占父输入的 ~2%。

**能测的路由**：三个任务都真的触发了委派（`AgentSpawnedEvent` 计数 1 / 1 / 2，T2 的改动清单
非空）——"委派这条路走不走得通"是可测的；**路由准确率**（模型会不会在该委派时委派）不可测。

**测不了的（必须写"待真实后端验证"）**：**完成率、遵循率、路由准确率**——模型桩按剧本回话，
用它测"委派有没有用"是循环论证。本实验只回答框架侧的 token 成本。

**局限（照抄实验设计第七节）**：

- 任务集只有 3 个，结论受任务选择影响；
- 模型桩的缓存模拟是估算，真实厂商的缓存策略各不相同；
- **只测了默认档写隔离**（私有目录）——工程档（git worktree）多一份完整副本与合并开销，
  成本结构不同，不在本实验范围；
- "注意力税"本身是模型侧现象，本实验只能用"父上下文增长"作为它的**代理指标**；
- 实验覆盖 M7 已实现的标记 / 清扫 / 活锁，不覆盖未来的上下文策略变化。

**抖动源**（脚本 `JITTER_SOURCES`，引用数字时必须一起看）：工作区路径进系统提示的
environment 段（四格目录名等长才可比，换根目录 / 换机器数字会整体平移）；写隔离让子写
`.meteor/agents/<id>/calc.py`、父写 `calc.py`（+21 字符），T2 的自测命令里子还多一段
`sys.path` 前缀（+64 字符）——量级约几十个估算 token（T2 多付的 1% 上下），不改变结论方向；
自测命令用 `sys.executable`；T3 两个子并发，只汇总按 agent 分组的量；实验用"全部批准"的审批器；
D 格要多跑一遍干跑（`<格>-<任务>-dry`）才能用父自己的事件算出三段。

**实验顺带发现**：默认档的 `scan_private_dir` 会把子智能体自跑测试留下的
`__pycache__/*.pyc` 计入改动清单，而工程档的 `collect_worktree_changes` 明确排除了
`.pytest_cache` / `__pycache__`——两档口径不一致。实验里用 `python -B` 规避；
**M7-16 收尾时已修**（`private_dirs.EXCLUDED_DIR_NAMES` 与工程档对齐，回归用例锁住口径，
见 [ADR-0024](0024-write-isolation.md)）。
另：**依据上限 12 条在本次实验里没有被触发**（最多 8 条），这个上限本身仍未校准。

## 推翻条件

- 出现"子智能体必须比父更宽"的真实需求 → 那说明边界模型缺了一档，
  应该加**判定档位**而不是放宽继承；
- 真实模型数据显示交接税远低于注意力税、或"关键依据"被证明是负担
  → 重做 M7-15 实验并改回传格式；
- **真实后端上三段回传让父输入增长 > 20%**（本实验估算只有 +1.8%～+2.7%），或依据条数常年打满
  12 条上限 → 改成"依据按需给"（父显式要求时才回传 `evidence`）；
- **真实任务里委派的树合计成本并不比直做高**（子侧被缓存 / 并行抵消；本实验估算里未命中口径
  多付 +52%～+102%）→ "委派贵"这条要改写，工具说明书里的劝阻口径也要跟着改；
- 私有目录清单里的副产物（`__pycache__` 等）导致父误合并 → 先修扫描器再谈回传格式；
- 树级预算的自上而下分配在真实任务里明显不合理 → 改成共享账本（要同时改守卫规则 17）。


## 结项后复审修正（2026-12-30）

结项后对整条树线做了一轮深入审查（六路并行、每条发现带复现），修掉的问题与随之定下的口径：

- **派生记录带上的子规格**：`agent_spawned` 新增 `allowed_tools` 与 `budget_max_steps` /
  `budget_max_tokens` / `budget_max_cost_cents`（均有默认值，旧日志照常读出）。此前恢复只能沿用父的
  工具白名单与预算——一个被收窄成只读工具的子智能体，恢复后会悄悄拿回全部工具与更宽的预算。
  恢复时按记录重建；日志里记的 `max_depth` 夹在"父剩余额度 − 1"之内（伪造的 `max_depth=99` 不再原样生效）。
- **委派的收尾路径不再泄漏子句柄**：子智能体跑完之后的取证据 / 清单 / 通知 / 投递 / 回收任何一步抛异常，
  都先回收子节点再上抛（此前异常会让一个"已完成"却永远没有 `agent_finished` 的节点留在 `children` 里）。
- **`agent_finished` 的时序**：取消一个正在跑的子智能体时，结束事件等它的 turn 收尾后再补记
  （`AgentHandle.pending_finish_reason` → `agent/cleanup.py`），不再先宣告"结束了"再冒出三条它的事件。
- **`max_steps` 与 inbox**：迟到的转向消息让循环再跑一步，这一步同样计入 `max_steps`（此前可绕过步数上限）。
- **结构层不变量**：导出的 `spawn_child` 自己就做边界收窄（只读父派不出 `danger-full-access` 的子）；
  `narrow_boundary` 不再接受"子自己的私有目录"——父的 `write_root` 不在 `.meteor/agents` 下时它不是收窄。
  工程档子智能体不能再派会写文件的后代（默认档孙智能体的私有目录落在它的 worktree 之外），报错如实说明。
- **日志加强不变量**：同一个 `child_id` 只能派生一次；`agent_finished` 必须跟在派生之后且只出现一次、不能是根；
  `agent_finished.reason` 是封闭集合；空的 `agent_id` / `child_id` 读不出来。带 `parent_id` 却没有派生记录的
  智能体**仍不报**（`attach_child` 本来就不记派生事件，见 `context/recovery.py` 的已知局限）。
- **一次失败的追加不再留下 seq 空洞**：`FileSessionLog.append` 先序列化再分配序号。
- **分叉带走前像**：分叉会话复制分叉点之前全部 `SnapshotEvent` 指向的快照（清单条目 + 文件），
  此前分叉会话的日志说"可撤销"、撤销时却报快照缺失。
- **恢复出的子节点补判定器**：`wire_recovered_children` 在根装好判定器之后沿树给子节点派生
  判定器 / 审批器 / 沙箱状态（此前 CLI / TUI 恢复路径只给根装，子的 `engine is None` 等于免判定）。
  宽松恢复接回来的未完成子节点，在根下一轮正常结束时按"父结束则子必须结束"收尾。
- **子智能体名字与 id**：名字只允许字母、数字、点、下划线、连字符（它同时是私有目录名与分支名的一部分）；
  id 判重按"文件系统眼的同名"（NFC + 大小写折叠），`Writer` 与 `writer` 不再共用一个目录。
- **回传的依据**里每条 bash 命令原文最多保留 200 字（摘要，不是正文）。

回归用例：`tests/test_m7_deep_review.py`。

## 相关

- [原理 09 · 多智能体](../../10-concepts/09-multi-agent.md)
- [ADR-0004 · 多智能体是一等公民](0004-multi-agent-first-class.md)
- [ADR-0006 · 边界内完全信任](0006-trust-boundary.md)
- [ADR-0011 · 前端架构](0011-frontend-architecture.md)
- [ADR-0018 · 权限判定与审批接缝](0018-permission-and-approval.md)
- [ADR-0019 · 重试、降级与预算](0019-retry-fallback-budget.md)
