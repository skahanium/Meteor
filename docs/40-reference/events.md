# 事件类型字典

> 状态：已定稿（M4 结束时补齐；M3/M2 欠账一并还上）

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
| `SideEffectEvent` | `side_effect` | 见下 | 管道（M3） | 否 |
| `ContextMarkedEvent` | `context_marked` | 见下 | 标记器 / 模型（M4） | **否**（内部信号） |
| `CompactionSummaryEvent` | `compaction_summary` | 见下 | 清扫（M4） | **是**（ADR-0014 要求"让模型知道"） |
| `CompactionPausedEvent` | `compaction_paused` | 见下 | 活锁检测（M4-5） | **否**（内部信号） |
| `SweepRequestedEvent` | `sweep_requested` | 见下 | 模型（M4-4） | **否**（内部信号） |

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
| `reversible` | `bool` | 是否可逆。**M3 一律为 `false`**——还没有快照/undo（M5 才有），不提前假装可逆 |

只在操作**真的成功**时记：被拒绝、失败、取消的操作没有副作用。

### `ContextMarkedEvent`（M4）

一条"这段历史已经没用了"的标记。**标记廉价**：只追加这一条事件，
不改写历史、不破坏前缀缓存（真正跳过内容的是清扫）。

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
