# ADR-0019：重试、降级与预算

> 状态：草稿（M5 开工时写，M5 收尾定稿）
> 日期：2026-12-25（2026-12-24 修订：补 M5-3/M5-4 落地细节——重试包装、`Retry-After` 读取与降级接线；
> 2026-12-25 修订：补 M5-5/M5-6 落地细节——账本/价目表、成本口径修正、会话累计语义与连续截断熔断）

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
  不重试（否则前端会看到重复文本）。可重试：429 / 408 / 5xx（`retry_on_status` 可配）、
  `ModelTimeoutError`、`ModelConnectionError`、零事件前的 `ModelStreamError`。
  不可重试：401 / 403 / 404 等其余 4xx；**取消（`CancelError` / `asyncio.CancelledError`）
  绝不重试**。
- **退避**：指数退避 + 可配抖动；`Retry-After` 响应头优先（`ModelHTTPError.headers` 保留响应头，用大小写不敏感的 `header()` 读取）。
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
- `max_tokens` 从"每轮"改成"会话累计"是语义变更（既有用例已更新并保留旧注释）；
- 成本估算依赖用户配置的价目表与缓存拆分口径；缺价项时 `max_cost` 不生效；
- 连续截断阈值 3 是拍的；达到阈值即熔断，阈值不对会早停或白烧步数。

## 相关

- [原理 06 · 可靠性](../../10-concepts/06-reliability.md)
- [ADR-0002 · 第一个模型协议](0002-first-model-protocol.md)
- [ADR-0006 · 边界内完全信任](0006-trust-boundary.md)
- [ADR-0014 · 上下文清理](0014-context-edit-scheduling.md)
