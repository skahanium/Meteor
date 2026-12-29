# M7 施工计划：多智能体完整

> 生命周期：M7 阶段结束时删除。结论回写 `docs/10-concepts/09-multi-agent.md`、
> `docs/20-design/decisions/0023-agent-tree-and-delegation.md`、
> `docs/20-design/decisions/0024-write-isolation.md`、
> `docs/20-design/decisions/0025-tui-frontend.md`、
> `docs/20-design/decisions/0026-self-built-tools-l2.md`、
> `docs/20-design/decisions/0004-multi-agent-first-class.md`（修订）、
> `docs/20-design/decisions/0005-self-built-tools.md`（修订）、
> `docs/20-design/decisions/0007-sandbox-stages.md`（修订）、
> `docs/20-design/decisions/0011-frontend-architecture.md`（修订）、
> `docs/20-design/decisions/0016-core-tool-surface.md`（修订）、
> `docs/20-design/decisions/0018-permission-and-approval.md`（修订）、
> `docs/20-design/decisions/0019-retry-fallback-budget.md`（修订）、
> `docs/20-design/overview.md`（含三张 SVG）、`docs/20-design/boundary.md`、
> `docs/20-design/decoupling.md`、`docs/40-reference/events.md`、
> `docs/40-reference/config.md`、`docs/30-guide/debugging.md`、
> `docs/30-guide/testing.md`、`docs/30-guide/development.md`、
> `docs/00-why/glossary.md` 与 `docs/90-roadmap.md`。

## 一、目标

**让 Meteor 从"树里只有一个节点"变成真正的多智能体**：模型可以派子智能体、
子智能体有独立的上下文与收窄的边界、预算与取消沿树传播、多个智能体并发时各有各的写目录、
人能在 TUI 里看到整棵树并随时回答待批准的请求。

**学到**：智能体作为循环参数（ADR-0004）——多智能体不是新的一层，
而是"循环的参数化 + 一种工具"；以及上下文隔离的真实价值与它的交接税。

### 最高验收标准（三条）

1. **子智能体永远不能比父更宽**：子边界 = 父边界 ∩ 子规格，宪法层照常生效；
   预算有树级总量与每节点上限；父结束则子必须结束（不会留下"子还在跑、父已收尾"）。
2. **隔离上下文是真的**：子智能体的完整上下文不进父上下文，只回传
   "结果 + 关键依据 + 改动清单"；父智能体是唯一能写主工作区的角色。
3. **并发不打架、不撒谎**：多个子智能体并行时写目录互不冲突（两档写隔离）、
   审批请求不叠在一起、取消能一次传到整棵树；任何中断都补齐事件，不留悬空调用。

## 二、开工前的现状（已逐项核对代码）

| 位置 | 现状 | M7 要做什么 |
|---|---|---|
| `agent/handle.py` | `AgentHandle` 有 `parent_id`（`:82`）与 `record()`（先记日志再发事件）；**没有** `children` / `inbox` / `depth` / 父句柄引用；`snapshot()` 只描述自己一个节点 | 加树字段与 inbox；`snapshot()` 之外新增树级快照 |
| `types.py` | `AgentSpec.max_depth: int = 3`（`:498`）**全仓库无人读**；`AgentSnapshot`（`:501-511`）是**单节点**；`AgentStatus` 含 `waiting_approval` 但**无人用**（ADR-0018 决定六留给 M7） | `max_depth` 真正生效；新增 `TreeSnapshot`；`waiting_approval` 定形 |
| `agent/loop.py` | **287 行**（红线 300；`tests/test_budget_wiring.py` 要求 `< 291` → **余量 4 行**）；`01-agent-loop.md:151` 已预告 M7 要补 `drain_steering(agent.inbox)` 与 `maybe_compact(agent)` | 全部**外提**（`agent/steering.py`），循环里只留一次调用 |
| `agent/budget.py` | 严格按 `agent.id` 投影（`_agent_events`）；守卫要求依赖集**恰好** `{meteor.types}` | 加树级总量（继续只用 `types` + Protocol 鸭子类型） |
| `agent/cleanup.py` | 登记簿每句柄一份、挂自己的令牌；`SessionStartup.close()` **只跑根句柄那一份** | 子句柄挂 `parent.cancel.child()`；树级清理入口 |
| `agent/recovery.py` / `agent/fork.py` | **丢 `parent_id`**，也不传父链上的 `engine` / `approver` / `sandbox` / `hooks` / `mcp`；`ForkPoint` 只有 `at_seq` / `before_user_message` | 恢复/分叉保留血缘与父链装配；子树分叉点 |
| `agent/undo.py` + `app/session_wiring.py` | 撤销**按 `agent_id` 过滤**（`session_wiring.py:599`），写前快照按 `(agent_id, tool_call_id)` 配对（`undo.py:300`）——跨智能体**不会串**前像，但"撤销一次委派产生的全部改动"**没有语义** | 定树上撤销的作用域（D18） |
| `app/session_wiring.py` | 快照存储挂在**根会话**（`SnapshotStore(info.snapshot_dir)`，`:299`）——子智能体的写**没有独立的快照归属** | 私有目录里的写是否可撤销、前像按什么路径记（M7-7 / D18） |
| `context/recovery.py` | `validate_log` 已有四条不变量（`seq` 连续 / 按 agent 配对 / 按 agent 配 turn / 血缘自洽） | 补多智能体加强不变量（深度、非根必填父指针、无环、turn 嵌套） |
| `context/marks.py` / `sweep.py` / `livelock.py` | `mark_context` **没有 `parent_id` 参数**（硬编码 `None`）；`sweep_context` / `check_livelock` 有参数但 `CompactingAssembler` 不传 | 补齐血缘（否则"子事件必须带父指针"的不变量会炸） |
| `tools/base.py` | `ToolRegistry` 只有 `register` / `get` / `names` / `narrow` / `specs`——**没有移除 API**（L2 淘汰要新增）；`ToolContext.parent_id` 已在（`:103`） | L2 的注册/摘除；`delegate` 走同一条管道 |
| `tools/pipeline.py` | 七步管道（查表 → 校验 → 判定 → 沙箱策略 → 闸门钩子 → 执行 → 截断 → 记账）；`approval_lock` 由 `loop.py:218` **每批工具新建** | 跨智能体共享审批串行化；队列式审批 |
| `app/permissions.py` | `wire_permissions` 每次**全新构造** `PermissionEngine`；没有"从父引擎派生"的入口；`readonly_enforced` 硬编码 `== 2` | 派生子引擎（继承规则/额外根/宪法层/只读根，只收窄边界）；`>= 2` |
| `app/repl.py` | `ReplRenderer` 是纯事件消费者；`_handle_fork`（`:274-348`）是"新分支要重装什么"的现成模板 | **退役**（D11）：命令迁 TUI，模板留给子智能体装配 |
| `app/approver.py` | `TerminalApprover` **阻塞式读一行**；`Approver` 协议已是异步 | 队列式非阻塞实现（TUI 的待批准队列） |
| `sandbox/base.py` | `SandboxLevel = Literal[1, 2]`（`:26-28`）——类型上没有第 3 级 | 加 `3`；第三层 provider 协议 + 探测 + 降级 + 横幅 |
| `testing/fake_model.py` | **单一全局剧本计数器**（`claim_step` 原子但不按 agent 分配；缓存模拟按全局前缀） | 按 agent 分配剧本（或进程内 scripted provider 桩）——**并行子智能体测试的前置阻塞项** |
| `tests/test_architecture_guard.py` | 28 条；两条前端守卫**只枚举 `json_mode.py` + `repl.py`**（`:61`、`:109`）——新增 `app/tui/` 会**自动逃过** | 主动把 `app/tui/` 纳入；新增 `agent/{tree,delegate,steering}.py` 的依赖规则 |
| `pyproject.toml` | 运行时依赖 `httpx` / `rich` / `prompt-toolkit`；**没有 `textual`** | 加 `textual`、移除 `prompt-toolkit`（D13） |
| 代码 docstring 断链 | `testing/fake_mcp.py:7` 与 `sandbox/seatbelt.py:4` 仍指向**已删的 `notes/m6/`**（M6-13 只扫了 Markdown） | M7-1 顺手修（改成指向 ADR / 原理） |
| 测试基线 | **2109 passed / 3 skipped**（M6-13 收尾后）；`basedpyright` 0/0；架构守卫 28 条；`loop.py` 287 行 | 每步零回归，收尾按 M6 校准 |

**M6 的教训（必须遵守）**：

1. **一步只做一件事**——M6-7 把"钩子装载"与"十格故障矩阵"塞进了一步（1320 行 + 接线）、
   M6-12 把"工具适配"与"权限门"塞进了一步（1341 行 + 改 4 个文件），两步都超了 1500 硬上限。
   M7 拆步时**机制与矩阵/门分开**。
2. **测试基座先行**——M6-10 先造了假 MCP 服务器，M6-11/12 的验收才不是空的。
   M7 的等价物是"按 agent 分配剧本的模型桩"（M7-2）：没有它，并行子智能体的每一步验收都是空的。
3. **收尾必须有端到端证据**——M6 开工时"没有任何一次端到端会话证据"，M6-13 补的是
   "三样合看的真实会话 + 逃逸矩阵实跑"。M7 每条线都要在收尾留下同款证据。
4. **文档里的将来时要统一清账**——M6-13 清了十几处"已落地却写将来时"，还发现两处代码 docstring
   断链；M7 收尾要扫 Markdown **与代码 docstring** 两处。

## 三、明确不做什么

| 不做 | 理由 |
|---|---|
| L3 持久化自造工具 / L4 进程内加载 | ADR-0005：L3 要人批准、L4 永不 |
| MCP 远程传输 / resources / prompts | M6 已定只做 stdio、只做 tools（Q14 / Q15） |
| 容器 / 微虚拟机隔离的**实现** | 愿景明确"留接口，不自己实现"；M7 只做第 3 级接口 |
| TMerge 式合并（重放廉价工具调用） | ADR-0004 列为"M7 之后"；两档写隔离已覆盖当前场景 |
| 智能体拆成独立进程 | `decoupling.md`：asyncio 够用 |
| 通用事件总线 / 事件注册中心 | `decoupling.md` 第 4 / 7 条 |
| 兄弟节点共享自造工具 | ADR-0005：A 造的工具默认只有 A 与其后代能用 |
| 把树遍历 / 委派 / steering 写进 `loop.py` | 原则 1：循环只做编排（余量只剩 4 行） |
| 跨会话委派 | `decoupling.md` 第 6 条只列"阻塞 / 非阻塞 / 跨会话"三种，跨会话留待后续 |

## 四、开工前要拍板的决定（写进 ADR-0023…0026）

| # | 问题 | 决定 | 代价 |
|---|---|---|---|
| D1 | 范围与顺序 | 七条线全含，拆 **17 步**；树 → 继承 → 委派 → inbox → 写隔离 → 恢复/分叉 → TUI → REPL 退役 → L2 → 第 3 级 → 实验 → 收尾 | 阶段长 |
| D2 | `delegate` 工具的落点 | 工具构造放 `agent/delegate.py`，由 `app/` 装配进注册表（`create_builtin_registry(extra_tools=…)`）——**`tools/` 不能依赖 `agent/`**（守卫规则 1） | 注册表装配从 `tools/` 移到 `app/`（或加参数） |
| D3 | 循环余量 | M7 在 `loop.py` **最多加 4 行**；`drain_steering` 与压缩检查全部外提到 `agent/steering.py`，循环只留一次调用 | 多一层间接（换来"循环不膨胀"） |
| D4 | 树级预算 | 树级总量 = 根的会话累计账本（已有）；每节点上限 = 子 spec 的 `budget`；子账本独立从自己的事件重算；`budget.py` **继续只依赖 `types`**（Protocol 鸭子类型，守住守卫规则 17） | 不能共享一个账本，只能自上而下分配 + 自下而上汇总 |
| D5 | 树级快照 | 新增 `TreeSnapshot`（节点 + 各自状态 / 预算 / 父子），**不改** `AgentSnapshot` 的单节点语义 | 两份快照要保持同步 |
| D6 | 审批通道 | 新增 `approval_requested` / `approval_resolved` 事件 + **队列式 `Approver`**（TUI 用，第三个实现）；`Approver.ask` 协议不变；跨智能体**共享一把审批锁** | 事件字典 + 第三个实现 |
| D7 | 新增事件与日志格式 | `LOG_FORMAT_VERSION` 保持 1；新事件带默认值 + `event_from_dict` 分支；`validate_log` 补多智能体加强不变量 | 旧日志兼容分支 |
| D8 | worktree 与脏改动 | 主工作区有未提交改动时**拒绝创建 worktree 并告知**（不自动 stash） | 用户要先提交 / 暂存 |
| D9 | L2 与"工具不做动态发现"的张力 | L2 是**模型显式注册**（不是服务器动态发现），与 `decoupling.md` 第 6 条兼容；摘除只在 turn 边界做、从注册表**尾部**移除以保顺序稳定；注册 / 摘除记事件、说明书变化打掉一次缓存如实记账 | 前缀缓存会因注册 / 摘除失效 |
| D10 | L2 上限与淘汰口径 | 每会话上限 **20**（ADR-0005 的示例值，拍板）；"长期不用" = 连续 **6** 轮未被调用则摘除（**拍的，待实测调整**） | 两个拍出来的数 |
| D11 | TUI 替换 REPL | `repl.py` 退役、`prompt-toolkit` 移除、`meteor` 无 `-p` 时默认 TUI；JSON 模式保留（第二个消费者）；非交互环境仍走 `-p` / `--json` | REPL 现成测试要迁 / 删；无 TTY 时 TUI 不可用 |
| D12 | 第 3 级接口形状 | `sandbox/isolation.py` 定义第三层 provider 协议（`level == 3`）+ 探测 + 降级（3→2→1，如实报告级别）+ 横幅文案；**不实现容器**；`readonly_enforced` 从 `== 2` 改成"≥ 2" | 多一层未实装的接口（原则 9：必须说清换来什么） |
| D13 | 依赖登记 | 加 `textual`、移除 `prompt-toolkit`（`pyproject.toml` + `pdm.lock` + ADR-0003 库表 + `development.md`） | 依赖变更 |
| D14 | 守卫 | 新增 `agent/{tree,delegate,steering}.py` 的依赖方向规则；把 `app/tui/` 纳入两条前端守卫；条数同步 `development.md`（已有元测试守这条） | 守卫维护成本 |
| D15 | 测试基座 | 扩 `FakeModel` 支持"按 agent 分配剧本"（或进程内 scripted provider 桩）；树夹具；并行用例确定性**不靠 sleep** | 基座本身约 1000 行 |
| D16 | 实验 | 委派 vs 直做的成本实验；结论只覆盖框架侧，不能测的如实写"待真实后端验证" | 结论硬度有限 |
| D17 | 长期文档分工 | 原理 09 = "智能体是循环的参数"；0023 树·委派·回传·inbox；0024 两档写隔离；0025 TUI 与审批队列；0026 L2；第 3 级接口写进 ADR-0007 修订留痕 | 4 篇 ADR 要各自有**真实备选方案**，否则按 `decisions/README.md` 规则不该写成 ADR |
| D18 | 树上撤销与写前快照的作用域 | 撤销**只作用于被撤销的那个智能体自己的副作用**（沿用现有 `agent_id` 过滤，**不隐式级联到子树**）；"撤销一次委派"是**显式动作**——父智能体看过回传里的改动清单后自己决定怎么撤；写前快照仍挂在根会话的 `snapshots/<id>/`，子智能体在私有目录里的写**同样记前像**（按私有目录前缀记路径），所以它可被撤销 | 树级"一键撤掉整棵子树"要留待后续；快照目录随子智能体数量增长 |

**D18 是本轮自查新增的**（发现树上撤销与写前快照缺语义），开工前请与 D1–D17 一并拍板。

**五条推翻条件**（写进对应 ADR）：出现"子智能体必须比父更宽"的真实需求 → 说明边界模型缺一档，
应该加**判定档位**而不是放宽继承；真实数据显示委派的交接税低于注意力税的交叉点比 ADR-0004 引的
深度 10 更浅 → 重做 M7-15 实验并改委派工具的劝阻文案；TUI 稳定后 REPL 的 `--plain` 仍有真实用户 →
把"替换"改成"并存"；第 3 级接口被真实需求催熟（容器可用且成本可接受）→ 补实现步骤；
用户实际期望"撤一次就把整个委派的改动全撤掉" → 把 D18 从"只撤自己"改成"显式级联"，
并给撤销加一个按子树收集的入口（撤销是破坏性动作，不能靠猜）。

## 五、分步施工单与体量配平

| 步骤 | 内容 | 施工单 | 依赖 | 预估体量 |
|---|---|---|---|---|
| M7-0 | 开工准备：总计划 + 17 份施工单 + 实验设计 + 原理 09 + ADR 0023–0026 草稿 | 本文件 | — | 文档 ~2200 |
| M7-1 | 探路：git worktree 隔离/合并/孤儿回收 + Textual 事件泵与审批队列 | [step-01-spike.md](m7/step-01-spike.md) | M7-0 | 探路 ~500 ✅（16+10 条实测，结论见 `m7/spike-surface.md`） |
| M7-2 | 测试基座：树夹具 + 按 agent 分配剧本的模型桩 | [step-02-test-harness.md](m7/step-02-test-harness.md) | M7-0 | 800–1100 ✅（29 用例，2138 passed） |
| M7-3 | 智能体树与子智能体生命周期 | [step-03-agent-tree.md](m7/step-03-agent-tree.md) | M7-2 | 1000–1300 ✅（33 用例，2173 passed） |
| M7-4 | 边界与预算沿树继承 | [step-04-inheritance.md](m7/step-04-inheritance.md) | M7-3 | 1000–1300 ✅（49 用例，2222 passed） |
| M7-5 | 委派工具与回传格式 | [step-05-delegate.md](m7/step-05-delegate.md) | M7-4 | 1000–1300 ✅（29 用例，2277 passed 含 M7-6） |
| M7-6 | inbox 与消息（steering / 子返回） | [step-06-inbox.md](m7/step-06-inbox.md) | M7-5 | 900–1200 ✅（25 用例，2277 passed，loop 289 行） |
| M7-7 | 写隔离·默认档（私有目录） | [step-07-write-isolation-private.md](m7/step-07-write-isolation-private.md) | M7-5 | 900–1200 ✅（47 用例，2325 passed，守卫 30 条） |
| M7-8 | 写隔离·工程档（git worktree） | [step-08-write-isolation-worktree.md](m7/step-08-write-isolation-worktree.md) | M7-7、**M7-1** | 1000–1400 ✅（68 用例，2395 passed，守卫 31 条） |
| M7-9 | 多智能体的恢复与分叉 | [step-09-recovery-fork.md](m7/step-09-recovery-fork.md) | M7-6 | 900–1200 ✅（28 用例，2418 passed，守卫 31 条） |
| M7-10 | TUI 骨架与事件泵 | [step-10-tui-skeleton.md](m7/step-10-tui-skeleton.md) | M7-3、**M7-1** | 1000–1300 ✅（24 用例，2438 passed，守卫 31 条） |
| M7-11 | TUI 四件套（树 / 折叠面板 / 待批准队列 / 预算仪表） | [step-11-tui-panels.md](m7/step-11-tui-panels.md) | M7-10、M7-4 | 1000–1400 ✅（10 用例，2457 passed，守卫 31 条） |
| M7-12 | REPL 退役与命令迁移 | [step-12-repl-retirement.md](m7/step-12-repl-retirement.md) | M7-11 | 900–1200 ✅（26 用例，2457 passed，守卫 31 条） |
| M7-13 | 自造工具 L2 | [step-13-self-built-tools-l2.md](m7/step-13-self-built-tools-l2.md) | M7-5 | 1000–1300 ✅（46 用例，2568 passed，守卫 31 条） |
| M7-14 | 拦截第 3 级接口 | [step-14-isolation-level-3.md](m7/step-14-isolation-level-3.md) | M7-0（可并行） | 700–1000 ✅（40 用例，2568 passed，守卫 31 条） |
| M7-15 | 委派成本实验 | [step-15-delegation-experiment.md](m7/step-15-delegation-experiment.md) | M7-5 | 实验 ~800 ✅（28 用例，2596 passed，守卫 31 条） |
| M7-16 | 收尾：定稿、文档回写、清理 | [step-16-closure.md](m7/step-16-closure.md) | 全部 | 文档 + 审计 |

**依赖不是全线性**：树线（M7-2→3→4→5→6→9）与写隔离线（M7-7→8）在 M7-5 之后并行；
TUI 线（M7-10→11→12）依赖树级快照（M7-3）与预算数据源（M7-4），但**不依赖**写隔离线；
L2（M7-13）只依赖树（作用域沿树）；第 3 级接口（M7-14）与树线**无依赖**，可全程并行。
**反常依赖 M7-8 → M7-1**（加粗）：工程档的坑（合并策略、孤儿 worktree 回收、脏改动）要先探路，
顺序被推迟时在总计划、施工单与状态块三处留痕。

**M7-1 探路结果（已跑完）**：两条线都判定**可行**（worktree 16 条用例：4 条硬限制 + 10 条坑；
Textual 10 条用例：6 可行 / 4 有坑 / 0 不可行），**没有触发降级**。
结论见 `notes/m7/spike-surface.md`；已把三条实测约束写死进 step-08 / step-10 的「二·五」节
（worktree 合并走 `git add -N` + `git diff --binary` + `git apply`、子智能体不提交；
TUI 事件泵走 `add_listener` 攒批 → `post_message`、`ctrl+c` 必须自己覆盖绑定）。

### 施工单的固定形态（每份都照这个写）

```markdown
# M7-N · 主题

> 生命周期：M7 阶段结束时删除。结论回写 `docs/...`（逐个列出回写目标）

> **状态：**（开工时回填）

## 一、目标        —— 这步要堵的漏口 / 要立的能力，末尾写清"现状核对"的 file:line
## 二、依赖        —— 依赖哪一步；**不依赖**哪些线（避免顺序被误读）
## 三、交付物      —— 新建 / 改写的文件与关键约束（加粗必须守住的）
## 四、验收标准    —— 可断言的具体条件 + 通用六项（端到端 / 恢复分叉 / basedpyright 0-0 /
                      loop.py ≤ 300 且 < 291 / 守卫条数 / 2109 零回归；不适用项要写原因）
## 五、风险与取舍  —— `风险 | 应对` 两列表
```

状态块在开工时回填四栏：**落地**（逐模块写改了什么、行数变化）、**新增测试数与文件**、
**与施工单不同需要说明的地方**、**局限**——收尾按它写复盘修复表（M5 / M6 的惯例）。
决定编号沿用 M5 / M6 的混排：**D = 已拍板的决定，Q = 待答问题**，连续编号。

### 体量配平规则

1. 每步 = 一个模块 + 它的测试 + 必要的接线；**目标 800–1200 行（含测试与文档），硬上限 1500**，超了再拆。
2. 估实现量按 M6 实测的三档比例分别换算：沙箱线 `tests:src ≈ 2.2:1`、skills 线 `≈ 1.3:1`、
   MCP 客户端线 `≈ 0.47:1`（真实子进程用例短而密）；**TUI 线预计实现占比最高，按 1:1 估**。
   M6 整体 `tests:src ≈ 1.8:1`、总量约 12 200 行（14 步）。
3. 每步必须能独立验证：零回归（基线 **2109 passed / 3 skipped**）+ `basedpyright` 0 error / 0 warning +
   `loop.py` ≤ 300（且 `< 291`）+ 架构守卫全过（开工时 28 条、现 31 条，条数有元测试守）+ `check_svg.py` 通过。
4. 每步验收标准必须含**真实端到端用例 + 恢复 / 分叉回归**（M4 教训：单测全绿但默认路径没走通）。
5. 探路步（M7-1）不写进 `src/`，产出是**结论 + 清单**，用来收缩下一步范围。
6. **机制与矩阵/门分开**（M6-7 / M6-12 的超限教训）：一步里既有"新机制"又有"十格矩阵"就拆两步。

## 六、施工中已知的坑

1. **`loop.py` 只剩 4 行余量**（开工时的状态；M7 落地后 290 行，仍 `< 291`）：`drain_steering` 与 `maybe_compact` 必须外提，循环里只留一次调用；
   `tests/test_budget_wiring.py` 的 `< 291` 与 `tests/test_agent_loop.py` 的 `≤ 300` 都会抓。
2. **`delegate` 的落点**：`tools/` 不能依赖 `agent/`（守卫规则 1），而委派要派生智能体——
   工具构造必须在 `agent/`，装配在 `app/`；`create_builtin_registry` 的顺序约定（说明书前缀缓存）不能破。
3. **并行子智能体与 `FakeModel`**：单一全局剧本计数器会让"哪一步属于哪个智能体"不确定、
   缓存模拟也算乱——**M7-2 不做完，后面每一步的并行验收都是空的**。
4. **审批会叠在一起**：`approval_lock` 现在每批工具一把；多个子智能体各自的 `ask` 会同时打到同一个
   `TerminalApprover`（阻塞读一行）。必须跨智能体共享串行化，TUI 还要改成队列式非阻塞。
5. **血缘会缺**：`mark_context` 没有 `parent_id` 参数、`CompactingAssembler` 不往 `sweep_context` /
   `check_livelock` 传——一旦加"子事件必须带父指针"的不变量就会炸；恢复 / 分叉现在也丢 `parent_id`。
6. **树级预算 vs 守卫规则 17**：`agent/budget.py` 的依赖集必须**恰好** `{meteor.types}`，
   树级账本只能用 Protocol 鸭子类型读日志（`_BudgetLog` 是现成范式）。
7. **写隔离的中间态**：默认档共享工作区读视图，可能读到父智能体正在改的中间状态；
   worktree 档基于 `HEAD`，不含主工作区未提交的脏改动（D8）。
8. **孤儿 worktree**：父智能体崩溃或会话中断后，`.meteor/worktrees/<id>/` 会留下孤儿——
   回收策略必须在 M7-8 落地并有用例（M5-8 的目录加固与 M6-13 的进程泄漏都是同类教训）。
9. **TUI 会自动逃过两条前端守卫**：`test_app_renderers_*` 只枚举 `json_mode.py` + `repl.py`，
   新增 `app/tui/` 不扩守卫就形同虚设。
10. **REPL 退役的连带面**：`run_repl` 是 `meteor` 无 `-p` 的默认入口；`_ScriptedSession` 夹具、
    `tests/test_session_wiring.py` 与 `tests/test_m1_review_fixes.py` 的 REPL 用例、两态 Ctrl-C、
    斜杠命令（`/snapshot` `/sessions` `/fork` `/undo` `/help`）都要迁；无 TTY 时必须仍有出路。
11. **L2 与前缀缓存**：注册 / 摘除工具会改工具说明书前缀 → 打掉一次缓存；
    摘除必须从注册表**尾部**移除、只在 turn 边界做，并如实记账。
12. **第 3 级只是接口**：`SandboxLevel` 要加 `3`，但**没有实现**——横幅必须如实说"第 3 级未实装"，
    否则就是 ADR-0007 点名的"以为有沙箱其实没有"。
13. **数字纪律**：L2 上限 20、淘汰 6 轮、委派深度、worktree 宽限期一律标"拍的 / 待实测调整"；
    实验数字标"估算"（`estimate_tokens`，4 字符 1 token），逃逸 / worktree 行为标"实测"。
14. **日志只追加 + `LOG_FORMAT_VERSION` 保持 1**：新事件（`agent_spawned` / `agent_finished` /
    `approval_requested` / `approval_resolved`）必须带默认值 + 严格 `event_from_dict` 分支，
    并满足 `validate_log` 的血缘不变量。
15. **投影确定性**：树级决策（预算分配、委派、回传裁剪）不能依赖时间与随机数，
    否则恢复 / 分叉后行为不一致（M4 租金、M5 预算、M6 沙箱策略同源）。
16. **撤销的作用域没有定义**：撤销按 `agent_id` 过滤（`session_wiring.py:599`）、快照按
    `(agent_id, tool_call_id)` 配对（`undo.py:300`）——跨智能体**不会串**前像，但
    "撤销一次委派产生的全部改动"没有任何语义；M7-4 必须把 D18 定下来，测试要覆盖
    "撤根不会误伤子的前像"与"撤子不会动根的文件"两格。
17. **写前快照与写隔离的交互**：快照存储挂在**根会话**（`session_wiring.py:299`），
    子智能体在 `.meteor/agents/<id>/` 里的写要可撤销，前像就得按私有目录路径记；
    工程档（worktree）里的写**不在主工作区**，撤销语义要单独说清（D18）——
    别让"能撤销"变成一句对不上的承诺。
18. **`TerminalApprover` 不是死代码**：REPL 退役后 `app/cli.py:598` 的 `-p` 非 JSON 单次模式
    仍然用它；只有 `repl.py:314` 的"分叉时换绑新令牌"那处随 REPL 一起退役。
    `app/permissions.py:11` 的 docstring（"只有 REPL 显式装 `TerminalApprover`"）要一并改正，
    否则文档与代码不一致（项目规则：视为 bug）。
19. **确定性比较要剔除计时字段**（M7-2 实测）：事件的 `ts` 与 `duration_ms`
    （`ToolResultEvent` 等）是墙钟读数、**不是状态**——`_drain()` 剔除它们之后，
    同一剧本 + 同一请求的两次运行才逐字段相同。别把它当"基座不确定"去改代码。
    另外测试基座有一条 AST 守门：`tests/test_m7_harness.py` 不允许出现
    `asyncio.sleep` / `time.sleep` 调用（"不靠 sleep"是硬纪律）。
20. **子预算的 `None` 不是"无上限"**（M7-4 实测）：`Budget(max_steps=30)` 造出来的子规格
    把 `max_tokens` / `max_cost` 留空，若按"没给就不限"理解，子就比父宽了（最隐蔽的放宽）。
    `app/inheritance.py` 的 `inherit_budget` 已把 `None` 定义为**沿用父的**，
    `max_steps` 取两者较小者——加新的继承维度时沿用这条口径。
21. **`AgentHandle.children` 存句柄而非 id**（M7-3 决定）：存 id 要配一张全局注册表；
    存句柄让树的状态全在父子指针里（无全局状态），代价是 `parent` / `children` 必须
    `repr=False, compare=False`（父子互指会让 `repr` 无限递归）。

## 七、阶段完成的判断标准（路线图三问）

1. **它能跑吗？** 全套测试绿灯、`basedpyright` 0 error / 0 warning、`loop.py` ≤ 300（且 `< 291`）、
   架构守卫（含 M7 新规则）全过；**委派 / 写隔离 / 审批 / 取消四张矩阵每格一个独立用例**，
   且并行子智能体用例在**确定性模型桩**下可复跑；
2. **它讲得清吗？** 原理 09 写完、ADR-0023…0026 定稿（ADR-0004 / 0005 / 0007 / 0011 / 0016 /
   0018 / 0019 修订留痕）、事件字典 / 配置项参考 / 调试指南 / 测试指南 / 开发指南 / 术语表 /
   解耦地图 / 路线图回写、三张 SVG 更新、Markdown **与代码 docstring** 0 断链、`check_svg.py` 通过；
3. **它验证了吗？** 用假模型 + 真实 CLI + X 光片看过一次**真实会话里的委派、子智能体回传、
   两档写隔离与待批准队列**；真实跑一次 worktree 创建 / 合并 / 孤儿回收并留下证据；
   降级路径（非 Git 仓库、无 TTY、无 textual）第 3 级未实装）也验证过。
