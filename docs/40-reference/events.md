# 事件类型字典

> 状态：已定稿（M4 结束时补齐 M3/M2 欠账；M5 增补五类记账事件与 `SideEffectEvent.snapshot_ref`；M7-3 增补 `agent_spawned` / `agent_finished`；M7-6 补齐 `parent_id` 血缘——标记 / 清扫 / 活锁 / 工具审计事件都带正确的父指针）

这一页是**查的东西**：每个事件的字段、谁产生它、它进不进模型上下文。
事件是 Meteor 的唯一事实来源（[ADR-0008](../20-design/decisions/0008-log-is-source-of-truth.md)），
所以这份字典就是"到底发生过什么"的完整清单。

## 通用头

每个事件都带这四个字段（`BaseEvent`）：

| 字段 | 类型 | 含义 |
|---|---|---|
| `type` | `str` | 事件类型（判别标签，同时是序列化后的 `type` 键） |
| `agent_id` | `str` | 属于哪个智能体 |
| `parent_id` | `str \| None` | 父智能体（根节点为 `null`） |
| `seq` | `int` | 日志序号，**只能由日志分配**，从 1 起严格连续 |
| `ts` | `str` | ISO-8601 UTC 时间戳 |

## 持久化事件（进日志，可恢复）

| 事件 | `type` | 关键字段 | 谁产生 | 进模型上下文？ |
|---|---|---|---|---|
| `TurnStartedEvent` | `turn_started` | `turn_id` | 循环 | 否 |
| `UserMessageEvent` | `user_message` | `message` | 前端 / 调用方 | **是** |
| `AssistantMessageEvent` | `assistant_message` | `message`、`finish_reason`、`usage` | 循环 | **是** |
| `ToolCallStartedEvent` | `tool_call_started` | `tool_call_id`、`name`、`arguments_raw` | 循环 | 否（提议本身已在 `assistant_message` 里） |
| `ToolResultEvent` | `tool_result` | `name`、`result`、`duration_ms` | 循环 | **是** |
| `HarnessMessageEvent` | `harness_message` | `message` | harness | **是** |
| `TurnFinishedEvent` | `turn_finished` | `turn_id`、`finish_reason`、`usage` | 循环 | 否 |
| `AgentCancelledEvent` | `agent_cancelled` | `reason` | 循环 | 否 |
| `ErrorEvent` | `error` | `code`、`message` | 循环 / 事件流 | 否 |
| `PermissionDecisionEvent` | `permission_decision` | 见下 | 管道（M3） | 否 |
| `ApprovalRequestedEvent` | `approval_requested` | 见下 | 管道（M7-11） | 否 |
| `ApprovalResolvedEvent` | `approval_resolved` | 见下 | 管道（M7-11） | 否 |
| `SideEffectEvent` | `side_effect` | 见下 | 管道（M3） | 否 |
| `ContextMarkedEvent` | `context_marked` | 见下 | 标记器 / 模型（M4） | **否**（内部信号） |
| `CompactionSummaryEvent` | `compaction_summary` | 见下 | 清扫（M4） | **是**（ADR-0014 要求"让模型知道"） |
| `CompactionPausedEvent` | `compaction_paused` | 见下 | 活锁检测（M4-5） | **否**（内部信号） |
| `SweepRequestedEvent` | `sweep_requested` | 见下 | 模型（M4-4） | **否**（内部信号） |
| `ModelAttemptEvent` | `model_attempt` | 见下 | 重试包装（M5-3） | **否** |
| `ModelDegradedEvent` | `model_degraded` | 见下 | 降级包装（M5-4） | **否** |
| `BudgetExhaustedEvent` | `budget_exhausted` | 见下 | 预算判定（M5-6） | **否** |
| `SnapshotEvent` | `snapshot` | 见下 | 写原语 / 快照存储（M5-9） | **否** |
| `UndoEvent` | `undo` | 见下 | undo（M5-10） | **否** |
| `SandboxDegradedEvent` | `sandbox_degraded` | 见下 | 沙箱接线（M6-2） | **否** |
| `HookEvent` | `hook` | 见下 | 钩子注册表（M6-6） | **否** |
| `SkillLoadedEvent` | `skill_loaded` | 见下 | `load_skill` 工具（M6-8） | **否** |
| `McpServerEvent` | `mcp_server` | 见下 | MCP 接线（M6-12） | **否** |
| `McpToolCallEvent` | `mcp_tool_call` | 见下 | MCP 工具适配（M6-12） | **否** |
| `AgentSpawnedEvent` | `agent_spawned` | 见下 | 树（M7-3） | **否** |
| `AgentFinishedEvent` | `agent_finished` | 见下 | 树（M7-3） | **否** |
| `WorktreeEvent` | `worktree` | 见下 | 工程档写隔离（M7-8） | **否** |
| `ToolRegisteredEvent` | `tool_registered` | 见下 | 自造工具 L2（M7-13） | **否** |
| `ToolRemovedEvent` | `tool_removed` | 见下 | 自造工具 L2（M7-13） | **否** |

> **异常兜底（M5-7）**：`run_agent` 对装配器/记账/注册表等未捕获异常用 `finally` 补一条
> `turn_finished(finish_reason="error")`（幂等，不重复写），并把当前轮尚未配对的工具调用
> 补成错误 `tool_result`；运行态 `status` 复位为 `error`、`active_tool_calls` 清空，
> 原始异常照常向上抛。取消时 `agent_cancelled.reason` 如实记录来源：
> `"用户按下 Ctrl-C"` / `"SIGTERM"` / `"强制中断"`（二次 Ctrl-C）。

### `PermissionDecisionEvent`（M3）

一次权限判定的记账。**只记账，不拦任何东西**。

| 字段 | 类型 | 含义 |
|---|---|---|
| `tool_call_id` | `str` | 对应哪次工具调用 |
| `tool_name` | `str` | 工具名 |
| `action` | `read` \| `write` \| `exec` \| `network` \| `unknown` | 操作类型 |
| `verdict` | `allow` \| `deny` \| `ask` \| `error` | 结论。**`error` 只由管道在判定失效时写入**，判定器本身只返回前三种 |
| `reason` | `str` | 人可读的理由 |
| `targets` | `tuple[str, ...]` | 被判定与被批准的**具体值**（规范化后的绝对路径 / 主机） |
| `approver` | `str \| None` | 谁答的审批（如 `terminal`、`deny-all`） |
| `decide_ms` | `int` | 判定耗时 |
| `approve_ms` | `int` | 等人回答的耗时（无审批为 0） |

`decide_ms` 与 `approve_ms` **必须分开**：混在一起就分不清"判定慢"和"人想得久"。

### `SideEffectEvent`（M3）

一次**真实发生过**的副作用。判定事件说"打算怎么做"，本事件说"实际发生了什么"。

| 字段 | 类型 | 含义 |
|---|---|---|
| `tool_call_id` | `str` | 对应哪次工具调用 |
| `tool_name` | `str` | 工具名 |
| `kind` | `file_write` \| `file_edit` \| `process_spawn` | 副作用类型 |
| `target` | `str` | 目标（规范化路径或命令行摘要） |
| `reversible` | `bool` | 是否可逆。**只有确实存了写前快照（`snapshot_ref` 非空）的写才为 `true`**；`bash` 的 `process_spawn` 没有路径、无法做单文件快照，仍如实记 `false` |
| `snapshot_ref` | `str \| None` | 写前快照的引用（M5-9 起）；无快照为 `null`。旧日志（无此字段）解码为 `null` |
| `sha256_after` | `str` | 这次写入**写进文件的内容**的 SHA-256（64 位十六进制）。撤销前比对文件现在的内容，不一致就不还原。只有文件写操作有；旧日志（无此字段）解码为空串，撤销时不比对 |

只在操作**真的成功**时记：被拒绝、失败、取消的操作没有副作用。
`reversible=true` 必须带非空 `snapshot_ref`（构造期与解码期都会拒绝无快照却记可逆的日志）；
`reversible=false` 时 `snapshot_ref` 可为 `null`。

### `ContextMarkedEvent`（M4）

一条"这段历史已经没用了"的标记。**标记廉价**：只追加这一条事件，
不改写历史、不破坏前缀缓存（真正跳过内容的是清扫）。

**M7-6 血缘补齐**：`mark_context(..., parent_id=)` 把父指针写进本事件
（`CompactingAssembler` 自动从该智能体的事件血缘里取；根为 `null`，旧日志照常解码
为 `null`）。同批补齐的还有 `CompactionSummaryEvent` / `CompactionPausedEvent` /
`SweepRequestedEvent` 与工具管道写出的 `PermissionDecisionEvent` / `SideEffectEvent` /
`SnapshotEvent`——子智能体的每条事件都带 `parent_id`。M7-11 的 `ApprovalRequestedEvent` /
`ApprovalResolvedEvent` 同样带 `parent_id`。

**不进模型上下文**：它是给清扫器用的内部信号——模型看到"某条历史被标记为无用了"
没有意义，只会被误导。这与 `CompactionSummaryEvent` 恰好相反。

| 字段 | 类型 | 含义 |
|---|---|---|
| `target_seq` | `int` | 被标记的**已存在**事件的序号 |
| `kind` | `superseded` \| `stale` \| `duplicate` \| `similar` \| `explicit` | 标记种类。前四类是确定性规则识别的死内容；`explicit` 是模型自己点名的（`mark_context` 工具） |
| `reason` | `str` | 人可读的理由 |
| `paths` | `tuple[Path, ...]` | 涉及的路径，供活锁检测。**是 `Path` 不是 `str`**——跨平台比较时大小写语义不同 |
| `source` | `rule` \| `model` | 标记来源。**2×2 实验的第二个变量靠它区分** |

### `CompactionSummaryEvent`（M4）

一次清扫的摘要——ADR-0014 要求清理"必须有记录、可逆到日志、让模型知道"。

**它与 M3 的判定/副作用事件待遇相反**：那些是纯审计数据，绝不能进模型上下文；
本事件**必须让模型知道**——模型不知道自己的历史被清掉了，就会重读被清掉的文件，
**这正是活锁的起点**（2612.29384 实测：六个 harness 里四个转到超时）。
投影方式：由装配器在摘要事件的位置投影成一条 `role="harness"` 提示消息（即清扫时历史的末尾，原则 4）。

| 字段 | 类型 | 含义 |
|---|---|---|
| `swept_seqs` | `tuple[int, ...]` | 被清扫的事件序号 |
| `kept_seqs` | `tuple[int, ...]` | 保留的序号 |
| `paths` | `tuple[Path, ...]` | 涉及的路径（活锁检测用） |
| `reason` | `str` | 为什么现在扫（如"累计租金达到买断价"） |
| `saved_tokens_estimate` | `int` | 估算省下的 token。**是估算**（4 字符 1 token），不是真实值 |

**原始事件一条都没丢**：清扫只是"投影时跳过"，日志里它们永远还在。

### `CompactionPausedEvent`（M4-5）

活锁命中后写入的"暂停清扫"标记。**暂停必须落日志**：放内存会在恢复会话后丢失，
而"恢复后接着烧同一个活锁"正是要防的事（2612.29384 实测有一次发了 1.32 亿输入 token
却没有结果）。

**不进模型上下文**：给模型看的是那条 `HarnessMessageEvent` 提示，暂停标记本身是
给清扫器看的内部信号。

| 字段 | 类型 | 含义 |
|---|---|---|
| `summary_seq` | `int` | 诱发这次重读的那次清扫（`CompactionSummaryEvent` 的序号），用来去重 |
| `paths` | `tuple[Path, ...]` | 被重读的路径 |
| `reason` | `str` | 人可读的理由 |
| `until_turn` | `int` | 暂停到第几个**用户轮次**结束。下一条用户消息到来即自动失效——不会永久卡死 |

### `SweepRequestedEvent`（M4-4）

模型**请求**清扫某些条目（`sweep_context` 工具写入）。**它只是请求，不是结果**：
真正扫哪几条由装配器判定——不存在的序号、暂停期间的清扫都不兑现。
工具不能绕过判定直接清，否则活锁防护形同虚设。

**不要求先标记**：模型自己点名就是它的判断。`model_self` 的定义是"模型自己管"，
框架再要求"必须先 `mark_context`"就等于替模型管了一半。

**不进模型上下文**：模型的意图已经在它的工具调用里，真正要告诉模型的是之后那条
`CompactionSummaryEvent`。

| 字段 | 类型 | 含义 |
|---|---|---|
| `requested_seqs` | `tuple[int, ...]` | 模型点名要清扫的序号 |
| `reason` | `str` | 模型自己写的理由（会带进清扫摘要） |

### `ModelAttemptEvent`（M5-3）

一次模型调用尝试的记账（**每次尝试都记，包括第一次**）——"重试了几次、为什么慢"
必须能从事后日志数出来。

| 字段 | 类型 | 含义 |
|---|---|---|
| `attempt` | `int` | 第几次尝试（从 1 起） |
| `max_attempts` | `int` | 重试策略的上限 |
| `delay_ms` | `int` | 本次尝试**之前**等待的退避（第一次为 0） |
| `error_kind` | `str` | 本次尝试失败的异常类名；成功为空串 |
| `status_code` | `int \| None` | HTTP 失败时的状态码（如 429） |
| `model` | `str` | 本次尝试**实际请求**的模型名；旧日志没有这个字段，解码为空串 |

`model` 用来区分"重试"与"换模型后再试"：降级之后备用模型的第 1 次尝试与主模型的
第 1 次尝试序号相同，只看 `attempt` 分不清。X 光片里的典型形态：
`[(1, deepseek-chat, 500), (2, deepseek-chat, 503), (1, backup-model, 成功)]`。

### `ModelDegradedEvent`（M5-4）

重试耗尽后切换到**显式配置**的备用模型/端点。降级必须留痕——否则用户只看到
"回复风格变了"却不知道发生了什么。

| 字段 | 类型 | 含义 |
|---|---|---|
| `from_model` | `str` | 原模型 |
| `to_model` | `str` | 降级到的模型/端点 |
| `reason` | `str` | 为什么降级 |
| `attempts` | `int` | 主模型耗尽前的尝试次数 |

### `BudgetExhaustedEvent`（M5-6）

预算触顶导致本轮停止。**"因为预算停下来了"与"模型自己说完了"必须在日志里分得清**。

| 字段 | 类型 | 含义 |
|---|---|---|
| `limit` | `max_steps` \| `max_tokens` \| `max_cost` \| `consecutive_truncations` \| `tree_max_tokens` \| `tree_max_cost` | 哪个维度触顶（后两个是树级总量，M7-4） |
| `used` | `int` | 已用量（`max_cost` 按"分"取整：元 × 100；其余维度为步/ token 计数） |
| `limit_value` | `int` | 上限值（同口径） |

预算判定每步开始时与每步落账后各查一次；超限时若该步带工具调用，那些工具不执行，
并按原序为每个 `tool_call_id` 写一条 `is_error=true` 的 `tool_result`（零悬空配对），
随后写本事件与 `turn_finished(finish_reason=<limit>)`。

**树级总量（M7-4）**：`tree_max_tokens` / `tree_max_cost` 是**整棵子树**（本节点 + 全部后代，
从日志里的 `agent_spawned` 展开）的累计用量超过树级上限——触发时取消整棵树的根令牌
（兄弟 / 子节点在下一个检查点停下）。每节点上限仍是节点自己的 `spec.budget`，
两者独立判定：节点先撞自己的上限就是 `max_tokens`，节点没超而子树超了才是 `tree_max_tokens`。

### `SnapshotEvent`（M5-9）

一次写前快照的记账（M5-9）。只有真的存下了前像，`SideEffectEvent` 才允许记 `reversible=true`；
快照存储位于宪法层 `<state_dir>/snapshots/<session_id>/`，`ref` 对应 `manifest.jsonl` 中的条目。

| 字段 | 类型 | 含义 |
|---|---|---|
| `tool_call_id` | `str` | 对应哪次工具调用 |
| `path` | `Path` | 被快照的目标文件（**是 `Path` 不是 `str`**） |
| `ref` | `str` | 快照引用（`SnapshotStore` 的文件名/标识） |
| `existed` | `bool` | 目标原先是否存在；`false` 表示无需前像，撤销即删除 |
| `bytes_before` | `int` | 写前字节数（新建时为 0） |

### `HarnessMessageEvent` 与撤销（M5-10）

`harness_message` 是 harness 以第三个身份对模型说话的通道（压缩提示、活锁提示、撤销提示）。
撤销**确有文件被还原**时，`UndoEvent` 之后会紧跟一条：告诉模型哪些路径已还原为写入前的
内容、哪些是新建文件已删除，并要求它以磁盘上的当前内容为准。撤销改的是磁盘，而模型的
上下文里还留着"我写过这个文件"的工具结果——不告诉它，它就会基于已经不存在的文件内容
继续工作。提示追加在末尾，前面的消息仍是"旧（前缀）"，不打掉前缀缓存。

| 字段 | 类型 | 含义 |
|---|---|---|
| `message` | `Message` | harness 以第三个身份对模型说的话（压缩提示、活锁提示、撤销提示） |

### `UndoEvent`（M5-10）

一次撤销操作的记账。**只追加、不改写历史**（原则 4 / ADR-0008）：
它记录还原了什么、跳过了什么，原日志前缀逐字不变。
`restored` / `skipped` 中的序号对应 `SideEffectEvent.seq`；已被既有 `UndoEvent`
记录过的序号不再参与后续规划（重复 undo 幂等）。CLI 离线撤销遇到脏日志
（尾部半行/校验问题）时拒绝执行、不修改源文件。

| 字段 | 类型 | 含义 |
|---|---|---|
| `restored` | `tuple[int, ...]` | 被还原的 `side_effect` 事件序号 |
| `skipped` | `tuple[int, ...]` | 跳过的序号（不可逆 / 被更晚的写遮蔽 / 文件在写入之后被改动过 / 快照缺失 / 还原失败） |
| `paths` | `tuple[Path, ...]` | 涉及的目标路径 |
| `reason` | `str` | 为什么撤销 |
| `skip_reasons` | `tuple[str, ...]` | 与 `skipped` 一一对应的跳过原因；旧日志没有这个字段，解码为空元组 |

### `SandboxDegradedEvent`（M6-2，M7-14 扩展）

**生效级别低于要求的级别**时记一条：第 1 级（没有操作系统强制）照旧；M7-14 起
**要求**第 3 级隔离环境（`require_isolation=True`）而拿不到时也记（`level=2`）。
默认会话不要求隔离环境，所以"第 3 级未实装"本身不记事件——记了就是谎报。
降级不是错误：会话照常进行，但必须留痕（ADR-0007 代价第三条点名的失败模式是
"以为有沙箱其实没有"）。

| 字段 | 类型 | 含义 |
|---|---|---|
| `platform` | `str` | 探测时的平台标识 |
| `reason` | `str` | 降级原因（横幅显示的就是这一句；要求第 3 级时同时写明第 3 级为什么没生效与实际生效的是什么） |
| `level` | `int` | **实际生效**的级别（`1` = 只有收窄 + 判定；`2` = 操作系统沙箱） |

### `HookEvent`（M6-6）

一个钩子在一个点上的结论。**决策不进上下文投影**——恢复 / 分叉不重放钩子。

| 字段 | 类型 | 含义 |
|---|---|---|
| `point` | `before_request` \| `permission` \| `after_turn` | 在哪个点触发 |
| `hook` | `str` | 钩子名（同一 `point` 下唯一） |
| `kind` | `observer` \| `gate` | 观察型还是闸门型 |
| `outcome` | `pass` \| `deny` \| `error` | 结论。`error` 只在钩子失效（异常 / 超时 / 返回格式错误）时出现 |
| `reason` | `str` | 拒绝原因；观察型返回 `deny_reason` 时写明"无拒绝能力、已忽略" |
| `error` | `str` | 失效时的错误（`TypeError: …` / `超时（5 秒）`） |
| `duration_ms` | `int` | 钩子耗时 |
| `tool_call_id` | `str` | `permission` 点上对应哪次工具调用（其余点为空串） |

### `SkillLoadedEvent`（M6-8）

一次技能全文加载。全文以**工具结果**进上下文（可被 M4 标记 / 清扫），本事件只是审计。

| 字段 | 类型 | 含义 |
|---|---|---|
| `name` | `str` | 技能名（= 文件名主干） |
| `bytes` | `int` | 全文**字节**数 |
| `has_verification` | `bool` | 装载后恒为 `true`；读到 `false` 说明装载规则被绕过了 |

### `McpServerEvent`（M6-12）

一台 MCP 服务器的连接结果。**连不上不是致命错误**：记一条 `ok=false`，会话照常——
只是那台服务器的工具没注册进来（与沙箱降级同款：如实记录、不静默）。

| 字段 | 类型 | 含义 |
|---|---|---|
| `server` | `str` | 配置里 `[[mcp]]` 的 `name` |
| `ok` | `bool` | 是否连上（`server/discover` + `tools/list` 成功） |
| `tools` | `int` | 实际注册进工具表的工具数（`allowed_tools` 收窄之后） |
| `error` | `str` | `ok=false` 时的原因（`类型名: 消息`） |
| `duration_ms` | `int` | 从启动子进程到注册完成的耗时 |

### `McpToolCallEvent`（M6-12）

一次 MCP 工具调用。工具结果本身已经进了上下文（成功是结果、失败是错误结果），
本事件是**审计**：谁、成没成、哪一类失败。

| 字段 | 类型 | 含义 |
|---|---|---|
| `server` | `str` | 服务器名 |
| `tool` | `str` | 远端的工具名（不带 `mcp__<server>__` 前缀） |
| `ok` | `bool` | 是否成功 |
| `error_kind` | `str` | 失败类别：`protocol` / `tool` / `timeout` / `crashed` / `cancelled` / `error` |
| `error` | `str` | 失败原因（可读） |
| `duration_ms` | `int` | 耗时 |

### `AgentSpawnedEvent`（M7-3）

一个子智能体被派生。**记在父的事件流上**（`agent_id` = 父、`parent_id` = 父的父）——
"谁派生了谁"从一条事件就读得出来。

| 字段 | 类型 | 含义 |
|---|---|---|
| `child_id` | `str` | 派生出的子智能体 id（整棵树里唯一） |
| `child_name` | `str` | 子规格的 `name` |
| `depth` | `int` | 子在树里的深度（根为 0，子 = 父 + 1） |
| `max_depth` | `int` | **生效的**深度上限（= 子 spec 的 `max_depth`） |
| `model` | `str` | 子用的模型名 |
| `allowed_tools` | `tuple[str, ...]` 或 `null` | 派生那一刻子智能体**实际可用**的工具名；恢复按它重建子的白名单（旧日志为 `null`，沿用父的） |
| `budget_max_steps` | `int` 或 `null` | 派生那一刻子智能体生效的每轮步数上限 |
| `budget_max_tokens` | `int` 或 `null` | 同上，会话累计 token 上限 |
| `budget_max_cost_cents` | `int` 或 `null` | 同上，成本上限（按"分"记整数） |

### `AgentFinishedEvent`（M7-3）

一个子智能体结束。**记在子智能体自己的事件流上**（`agent_id` = 子、`parent_id` = 父）——
结束是它自己的事。

| 字段 | 类型 | 含义 |
|---|---|---|
| `reason` | `str` | 结束原因：`completed` / `cancelled` / `error` |

### `WorktreeEvent`（M7-8）

工程档（git worktree）写隔离的记账事件。**不投影进模型上下文**——模型通过工具结果
（`delegate` / `merge_worktree`）知道发生了什么；这条事件是给审计与前端看的。

| 字段 | 类型 | 含义 |
|---|---|---|
| `action` | `str` | `created`（建了 worktree）/ `degraded`（非 Git / 零 commit 自动降级为默认档）/ `merged`（父显式合并成功）/ `merge_failed`（冲突或失败，主工作区未改）/ `cleaned`（清理 / 放弃） |
| `child_id` | `str` | 哪个子智能体的 worktree |
| `path` | `str` | worktree 路径 |
| `branch` | `str` | 分支名（`meteor/<child_id>`） |
| `files` | `tuple[str, ...]` | 合并的路径清单（相对工作区） |
| `reason` | `str` | 可读说明（降级 / 失败原因） |

### `ToolRegisteredEvent`（M7-13）

一个自造工具（L2）注册成功。记在**注册它的智能体**自己的事件流上（`agent_id` 就是作用域的拥有者：该工具只有它与它的后代能用，兄弟节点看不到）。`parameters` 与 `command` 原样落账——审计要能回答"当时被注册成什么样"，而不是只看现在的注册表。`tool_count` 是注册后该智能体工具表里的工具数（说明书前缀变长的幅度）。

| 字段 | 类型 | 含义 |
|---|---|---|
| `tool_name` | `str` | 工具名 |
| `description` | `str` | 注册时交的说明书 |
| `parameters` | `dict` | 注册时交的参数 JSON Schema |
| `command` | `str` | 命令模板（`{{参数名}}` 占位符） |
| `tool_count` | `int` | 注册后该智能体工具表里的工具数 |

### `ToolRemovedEvent`（M7-13）

一个自造工具被摘除（只在**拥有者自己的 turn 边界**：`reason="idle"`，连续 `idle_turns` 轮没被调用；轮次计数整棵树共享，但别的智能体的轮次不会摘它的工具）。摘除**按对象身份**移除（不会误删后代表里同名的别的工具）。记在**拥有者**的事件流上；`tool_count` 是摘除后拥有者工具表里的工具数。

| 字段 | 类型 | 含义 |
|---|---|---|
| `tool_name` | `str` | 工具名 |
| `reason` | `str` | 摘除原因（当前只有 `idle`） |
| `idle_turns` | `int` | 连续多少轮没被调用 |
| `tool_count` | `int` | 摘除后拥有者工具表里的工具数 |

### `ApprovalRequestedEvent`（M7-11）

一次审批请求**已经发出、正在等人回答**。与 `PermissionDecisionEvent` 的分工：判定事件记
"判了什么、最后怎样"（事后可查，含 `approve_ms`）；本事件在**发出请求的那一刻**落账——
前端不必等回答就能把请求放进待批准队列，并把该智能体显示为 `waiting_approval`。
记在发起请求的智能体自己的事件流上（带 `parent_id`）。
只有在**拿到共享审批锁之后**才落账：等锁期间被取消时请求还没发出，这条事件与对应的
`approval_resolved` 都不记（不留孤儿）。

| 字段 | 类型 | 含义 |
|---|---|---|
| `tool_call_id` | `str` | 对应的工具调用 |
| `tool_name` | `str` | 工具名 |
| `action` | `str` | 请求批准的动作：`read` / `write` / `exec` / `network` / `unknown` |
| `targets` | `tuple[str, ...]` | 请求批准的**具体值**（规范化后的路径 / 主机；opaque 工具可为空） |
| `reason` | `str` | 判定给出的原因（为什么需要人点头） |

### `ApprovalResolvedEvent`（M7-11）

一次审批请求**得到了回答**。`approved=False` 既可能是人拒绝、等待被打断
（`approver="cancelled"`），也可能是审批器自己出了错（`approver="error"`）——对工具调用来说
结果一样（按拒绝收尾），审计上要分得清。
与 `approval_requested` 成对出现（`tool_call_id` 相同）：请求一旦发出就一定有回答。

| 字段 | 类型 | 含义 |
|---|---|---|
| `tool_call_id` | `str` | 对应的工具调用 |
| `tool_name` | `str` | 工具名 |
| `approved` | `bool` | 是否批准 |
| `targets` | `tuple[str, ...]` | 实际批准的目标（以回答为准；等待被打断时为空） |
| `approver` | `str` | 谁回答的：审批器自报的名字（队列式审批器为 `tui`）；等待被打断时为 `cancelled`；审批器自身抛异常时为 `error` |

## 流式事件（不进日志）

| 事件 | `type` | 用途 |
|---|---|---|
| `TextDeltaEvent` | `text_delta` | 前端实时渲染文本增量 |
| `ReasoningDeltaEvent` | `reasoning_delta` | 前端实时渲染推理增量 |

它们描述**传输过程**而非"发生过什么"，写进日志会让恢复重建出碎片消息。
`event_from_dict()` 遇到它们会直接报错。

## 审计视图 vs 上下文视图

同一份日志可以投影出两种东西：

| 视图 | 函数 | 给谁看 | 包含哪些事件 |
|---|---|---|---|
| 上下文 | `DefaultContextAssembler.assemble()` | 模型 | 上表标"**是**"的事件 |
| 审计 | `project_audit()` | 人 | 全部（算出判定次数、结论、会话完成、副作用） |

审计事件**不进模型上下文**——它们是给人查的，不是给模型看的。
