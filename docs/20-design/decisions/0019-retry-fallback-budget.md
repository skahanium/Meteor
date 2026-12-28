# ADR-0019：重试、降级与预算

> 状态：**已定稿**（2026-12-26，M5 收尾）
> 日期：2026-12-25（2026-12-24 修订：补 M5-3/M5-4 落地细节——重试包装、`Retry-After` 读取与降级接线；
> 2026-12-25 修订：补 M5-5/M5-6 落地细节——账本/价目表、成本口径修正、会话累计语义与连续截断熔断；
> 2026-12-26 修订：M5 收尾审视——`Retry-After` 夹到 `max_delay` 并拒绝非有限值、全部 5xx 可重试、
> `ModelAttemptEvent` 带模型名、非有限配置值拒绝；补"语义澄清""局限"与"推翻条件"；
> 2026-12-26 修订（收口后）：显式指定的预算上限记进 `session.json`，恢复 / 分叉时沿用；
> 2026-12-27 修订：M7-4 树级预算——`tree_max_tokens` / `tree_max_cost`、树级投影与树级触顶取消整棵树）

## 背景

模型调用会超时/限流/断流，对话会越长越贵。M1–M3 把"出错就抛、用量只记账"做完了，
M5 要回答：**哪些失败该重试、重试到什么时候、重试完还不行怎么办、预算怎么才算得住？**

## 考虑过的方案

1. **把重试写进循环**：直接在 `loop.py` 的模型调用外包一个 `while`。
   问题：`loop.py` 只剩 9 行余量（300 行红线），而且循环会开始知道"尝试次数/退避"，
   违反原则 1；换一个 provider 就不能复用。
2. **重试放在 `model/` 的同层装饰器**（`overview.md:43` 早已规划"重试/降级包装"在 `model/`）：
   包装 `ModelProvider`，循环一行不改。
3. **不做重试、只报错**：最诚实但体验差——一次 429 就整轮失败。

## 决定

选方案 2。

- **重试边界**：**只在尚未产出任何 `ModelStreamEvent` 时重试**。已流出的 delta 失败后
  不重试（否则前端会看到重复文本）。可重试：429 / 408 / **全部 5xx**（`RetryPolicy.retry_on_status`
  在 Python 层可配；`config.toml` 目前只暴露 `retry_max_attempts` / `retry_base_delay`）、
  `ModelTimeoutError`、`ModelConnectionError`、零事件前的 `ModelStreamError`。
  不可重试：401 / 403 / 404 等其余 4xx；**取消（`CancelError` / `asyncio.CancelledError`）
  绝不重试**。
- **退避**：指数退避 + 可配抖动；`Retry-After` 响应头优先（`ModelHTTPError.headers` 保留响应头，用大小写不敏感的 `header()` 读取），
  但**同样夹到 `max_delay`**，非有限值（`inf` / `nan`）按"没有这个头"处理。
  默认 `max_attempts=3`、`base_delay=0.5s`、`max_delay=30s`、`jitter=0.2`
  （全部**拍的，待实测调整**）。
- **降级**：重试耗尽后，按**显式配置**的备用模型/端点（`fallback_models`）再试；
  记录 `ModelDegradedEvent`（from/to/reason/attempts）。**不自动降级到更弱模型、不自动改工具表**。
- **M5-3/M5-4 落地（2026-12-24）**：`model/retry.py` 的 `RetryingProvider` 与
  `model/fallback.py` 的 `FallbackProvider` 都是 `ModelProvider` 同层装饰器；
  每次尝试 / 每次切换通过注入回调写成 `ModelAttemptEvent` / `ModelDegradedEvent`，
  `model/` 不导入 `agent/` 或 `context/`。配置项 `retry_max_attempts` / `retry_base_delay` /
  `fallback_models`（CLI：`--retry-max-attempts` / `--retry-base-delay` / `--fallback-model`）；
  默认 `max_attempts=3` 即自动重试，`1` 关闭。接线在 `app/model_wiring.py`（构造模型栈并在
  会话恢复/分叉时把回调重新绑定到当前智能体）；未配置 `fallback_models` 时只有重试包装，
  行为与 M4 的模型调用一致（除多一条 `model_attempt` 记账）。
- **预算三维度**：`max_steps` 保持**每轮**（既有契约）；`max_tokens` / `max_cost` 改为
  **会话累计**、从日志投影重算（原则 2）。成本按可配置价目表（每百万 token，含缓存
  读取/缓存创建/普通未命中/输出四档）计算；**缺省不启用成本上限**，无价目表时不硬算钱。
- **超限收尾**：记 `BudgetExhaustedEvent`（limit / used / limit_value），
  保留已产出文本，`finish_reason` 为对应停止原因。
- **连续截断熔断**：连续 3 次 `finish_reason == "length"`（**拍的，待实测调整**）
  即停止，`finish_reason="consecutive_truncations"`；计数从日志的纯函数算。
- **M5-5/M5-6 落地（2026-12-25）**：`agent/budget.py` 的 `PriceTable`（共享在 `types.py`）/
  `cost_of` / `project_budget` / `stop_reason` / `count_consecutive_truncations` /
  `check_stop_detail` / `finish_budget_stop` 是纯函数；账本从本智能体的
  `AssistantMessageEvent` 重算（步数、`Usage` 合计、成本），跨轮累计。
  **成本口径**：`Usage.uncached_tokens = prompt_tokens - cached_tokens` 包含
  `cache_creation_tokens`；四档计价把缓存创建从 `uncached_tokens` 中扣出后分别乘
  单价（普通未缓存输入 / 缓存读取 / 缓存创建 / 输出），缺任一价项返回 `None` 不硬算钱；
  `parse_usage` 不再把 DeepSeek `prompt_cache_miss_tokens` 映射为
  `cache_creation_tokens`（miss 是未命中，已含在 `uncached_tokens`；修正避免重复计费）。
  配置项 `max_tokens`（`--max-tokens` / `METEOR_MAX_TOKENS`）、`max_cost`（`--max-cost` /
  `METEOR_MAX_COST`，**元**）与 `config.toml` 的 `[pricing]`（`input` / `cached` /
  `cache_creation` / `output`，**每百万 token**；缺任一档时 `cost_of` 返回 `None`、`max_cost` 不生效）；
  全缺省不启用对应上限。`max_cost` 在日志事件里按「分」记整数（元 × 100 取整）。
  循环在**每步落账后**也判定一次（单步跨过上限立即停止，不再滞后到下一轮）；
  超限时候选工具不执行、按原序配对错误 `ToolResultEvent`，`RunResult.text` 保留本轮
  最后一条助手回复正文。连续截断按**本轮**最后一条 `TurnStartedEvent` 之后计数
  （中间一次非 `length` 助手回复清零；新轮重新计数，不会永久卡死）。
  恢复/分叉（`restore_agent` / `fork_agent` / `session_wiring` 四个入口）显式接收
  `Budget` 与 `PriceTable`，不丢预算配置（M4 教训）。
- **M5 收尾审视修订（2026-12-26）**：
  - `Retry-After` 曾被原样采用且不校验：服务端返回 `3600` 会让循环睡一小时，返回 `inf`
    则永远不醒。现在 `parse_retry_after` 拒绝非有限值，`retry_delay` 把它夹到 `max_delay`——
    服务端要求等一小时时按 `max_delay` 等再试，好过整个循环看起来卡死；需要更长等待就调大
    `max_delay`（Python 层）。
  - 文档写"5xx 可重试"，默认清单却只有 500 / 502 / 503 / 504。现在默认清单是
    `(408, 429, *range(500, 600))`：服务端错误一律视为值得再试（与主流 SDK 一致）；
    个别必然失败的码（如 501）最多多浪费 `max_attempts - 1` 次请求，换来一张不会漏项的清单。
  - `ModelAttemptEvent` 新增 `model` 字段（默认空串，旧日志照常解码）：降级之后备用模型的
    "第 1 次尝试"与主模型的"第 1 次尝试"序号相同，没有模型名就无法从事后日志里分辨
    "重试了几次"与"换模型后又试了几次"。接线处（`app/model_wiring.py`）给每个端点的尝试回调
    补上默认模型名，请求自带模型名（子智能体）时保留。
  - `RetryPolicy` 与配置的 `timeout` / `retry_base_delay` 拒绝 `nan` / `inf`：`nan` 的所有比较
    都是假，只写 `< 0` 拦不住它，随后每次退避都会变成夹到的上限。
  - 设置了 `max_cost` 但价目表缺失或不完整时，CLI / TUI 启动即提示"成本上限不会生效"（`--json` 写 stderr，TUI 显示在通知区）。

### 语义澄清（收尾时对照矩阵测试核实）

- **`max_steps` 是"步"的上限**：超限那一步的**工具会执行完**，然后在下一次模型调用之前停下。
  它约束的是"最多问模型几次"，不是"最多改几次文件"。
- **`max_tokens` / `max_cost` 是单步跨线即停**：这一步的用量落账后已经超限，候选工具调用
  **不执行**，按原序配对"预算耗尽"的错误结果，已产出的文本保留。
- 两个维度都是**会话累计**从日志重算，恢复/分叉后继续累计。
- **显式指定的上限跟着会话走**（收口后的补充）：`max_tokens` / `max_cost` 是会话累计上限，
  如果每次启动都以当次参数为准，重启一次就清零——等于重启就能绕过上限。所以命令行
  显式给过的 `--max-*` 会记进 `session.json` 的 `budget`，恢复 / 分叉时的优先级与
  model / workspace 是同一条规则：**命令行显式指定 > 会话里记录的 > 本次启动的其余配置**
  （环境变量 / `config.toml` / 默认值）。只有命令行给过的维度才会被记录：`config.toml`
  里的值仍是每次启动的默认值，之后收紧全局配置对旧会话照样生效。恢复时显式传入新上限
  会覆盖并更新记录；价目表不记录（它是配置，不是会话状态）。
- **降级在主端点任何"零事件失败"后都会触发**，包括 401 / 404 这类不重试的错误：备用目标在
  Python 层可以配不同的 `base_url` / `api_key`（`FallbackTarget`），这正是"换端点"的意义；
  `config.toml` / CLI 目前只能换**模型名**（同一端点、同一 Key），这种配置下 401 多半会再失败一次，
  代价是一次很快的请求。

## M7-4 修订：树级预算（2026-12-27）

ADR-0004 的"预算有树级总量和每节点上限"在 M5 时只落了**根节点**那一份（`max_tokens` /
`max_cost` 是会话累计）。M7-4 把树级总量与每节点上限分开落地：

- **两个新上限**（`BudgetLimit` 加两项）：`tree_max_tokens` / `tree_max_cost`——
  **整棵子树**（本节点 + 全部后代）的累计用量 vs 树级上限。每节点上限仍是节点自己的
  `spec.budget`（`max_tokens` / `max_cost`）；**`max_steps` 不参与树级判定**（每节点每轮）。
- **树级投影** `agent/budget.py` 的 `project_tree_budget(log, agent_id, prices=)`：
  从日志里的 `AgentSpawnedEvent`（记在父的事件流上，`agent_id`=父、`child_id`=子）
  逐层展开子树，再把子树成员的事件交给 `_project_from_events` 累计——
  **纯函数、只读日志、不读句柄树**（恢复 / 分叉后的日志一样能算）。
  `tree_stop_detail(log, agent_id, tree_budget=, prices=)` 判这两个维度。
  **依赖集仍是恰好 `{meteor.types}`**（守卫规则 17 不变；`_BudgetLog` Protocol 加了
  `all_events()`——子树成员只能从整份日志里认出来）。
- **判定顺序**（`check_stop_detail`）：先节点上限（`max_steps` / `max_tokens` / `max_cost` /
  `consecutive_truncations`），再树级上限。节点先撞自己的上限就是节点级原因（更具体），
  节点没超而子树超了才是 `tree_max_tokens` / `tree_max_cost`。
- **树级触顶 = 整棵树停**（`finish_budget_stop`）：`_cancel_whole_tree(agent, limit)` 沿
  `parent` 指针走到根并 `root.cancel.cancel(limit)`——级联到全部后代（`cancel.py` 的
  树形令牌树）；兄弟节点在下一次 `check_stop_detail` 看到取消时停下。
- **树级预算从哪来**：`AgentHandle.tree_budget` 字段（`Budget | None`）。**权威是根的**
  （`agent/tree.py::effective_tree_budget` 沿 `parent` 指针走到根再取）：根的显式
  `tree_budget` 优先，缺省 `None` 时**根用自己的 `spec.budget` 当树级总量**
  （根 = 树的会话累计账本）；`spawn_child` / `spawn_inherited_child` 把同一份值继承给
  子节点。`check_stop_detail` 判树级时一律从**根**投影整棵树（`project_tree_budget(log, root.id)`）——
  非根节点更窄的 `spec.budget` 只是它的节点上限，不会变成整棵树的上限。
- **子智能体的预算不进 `session.json`**：`SessionBudget` 记的仍是**根会话**的显式上限
  （`max_steps` / `max_tokens` / `max_cost` 三把键）。子节点上限与 `tree_budget` 是
  **本次运行**的规格，不落盘——否则一次子智能体的临时预算会被下一次恢复当成会话预算。
  测试断言：`tests/test_m7_inheritance.py::TestChildBudgetNotPersisted` 两格
  （子节点更窄的 `max_tokens` / `max_cost` 不出现在 `session.json` 里；画树后
  `save_session_budget` 写回仍只有根那一份）。

## 局限

- **树级判定的时机**（M7-4）：只在**节点自己进循环**时触发——别的节点跑到线时该节点要等
  下一次 `check_stop_detail` 才停（根令牌立即取消，兄弟节点在下一个检查点看到取消）；
- **树级预算不能共享一个账本**（D4）——只有自上而下分配 + 自下而上汇总；
- **没有树结构时**（恢复 / 分叉出的单句柄）`tree_budget` 为 `None`，只按节点自己的预算判；
- **不返回 `usage` 的后端**让 `max_tokens` / `max_cost` 永远不触发（无用量可算）；当前后端
  （Chat Completions + `include_usage`）不受影响。
- 退避参数与连续截断阈值都是拍的，未在真实后端压测。
- 预算依赖服务端自报的 `usage`，服务端少报就少算。

## 推翻条件

- 真实后端数据表明 `Retry-After` 超过 `max_delay` 时"等够再试"的成功率明显更高 → 改成允许
  `Retry-After` 单独配一个更高的上限；
- 需要按状态码精细控制重试（例如明确不重试 501）→ 把 `retry_on_status` 暴露到配置；
- 后端不返回 `usage` 却需要预算 → 引入本地 token 估算并标注"估算"；
- 需要"解除"某个会话已记录的上限（恢复时把它改成不限制）→ 目前只能显式给一个更大的值；
  若这种需求常见，再定义显式的"不限制"写法。

## 理由

- 重试包装放 `model/` 保持原则 1 且可复用；`CancelError` 不在 `ModelError` 下是既有契约
  （`model/base.py:1-6`），重试只需按 `ModelError` 捕获并显式排除取消；
- 零事件才重试保护了流式体验与前端增量；
- 预算从日志重算使恢复/分叉后行为一致（M4 租金同源），`max_steps` 每轮保留既有语义；
- 成本不内置真实价目表（ADR-0014 立场），缺省不算钱；
- 成本四档按缓存拆分分别计价且互相不重叠，避免"total_tokens × 单价"那种符号都可能
  反转的错误结论；无价目表时只记 token、不硬算钱；
- 连续截断熔断由日志纯函数算，不存循环内存状态——恢复会话后计数一致。

## 代价

- 重试时每次尝试都要记一条 `ModelAttemptEvent`，日志变长；
- `max_tokens` 从"每轮"改成"会话累计"是语义变更，既有用例与文档要同步更新；
- 降级需要用户显式配置备用端点；未配置时行为与 M4 完全一致；
- 退避参数都是拍的，未在真实后端实测；没有真实 API Key 时测试用注入的 fake sleep；
- 成本估算依赖用户配置的价目表与缓存拆分口径；缺价项时 `max_cost` 不生效；
- 连续截断阈值 3 是拍的；达到阈值即熔断，阈值不对会早停或白烧步数。

## 相关

- [原理 06 · 可靠性](../../10-concepts/06-reliability.md)
- [ADR-0002 · 第一个模型协议](0002-first-model-protocol.md)
- [ADR-0006 · 边界内完全信任](0006-trust-boundary.md)
- [ADR-0014 · 上下文清理](0014-context-edit-scheduling.md)
