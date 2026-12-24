# M5-5 · 预算账本与价目表

> 生命周期：M5 阶段结束时删除。结论回写 `docs/20-design/decisions/0019-retry-fallback-budget.md` 与
> `docs/10-concepts/06-reliability.md`。

> **状态：已完成**（2026-12-25）。落地：`agent/budget.py`（`PriceTable` / `cost_of` /
> `project_budget` / `BudgetLedger` / `stop_reason` / `count_consecutive_truncations`）；
> `PriceTable` 放在 `types.py` 共享词汇表（`config.py` 与 `agent/handle.py` 都要用，
> 分层只向下）；`Budget.max_cost` 已加；`parse_usage` 修正：DeepSeek
> `prompt_cache_miss_tokens` 不再映射成 `cache_creation_tokens`（unmissed 已在
> `uncached_tokens` 里，避免重复计费）；`capture.py` 同口径修正。成本四档把
> `cache_creation_tokens` 从 `uncached_tokens` 中扣出后分别计价（反例测试钉死）。
> 专项测试 36 个（`tests/test_budget_ledger.py`）；全套 1295 passed / 2 skipped。

## 一、目标

把预算从"循环里两个 if"升级为**可重算、可解释**的账本：轮数、token、成本三维度；
成本按 `Usage` 的缓存拆分分别计价；**状态从日志重算**（原则 2，恢复会话后一致）。

## 二、依赖

M5-2（`BudgetExhaustedEvent`）。**不依赖** M5-1/3/4。

## 三、交付物

- `src/meteor/agent/budget.py`（新建，只依赖 `types.py`）：
  - `PriceTable`（frozen）：`input_per_million: float | None`、`cached_per_million: float | None`、
    `cache_creation_per_million: float | None`、`output_per_million: float | None`；
    全 `None` = 不算成本、只记 token；
  - `cost_of(usage, prices) -> float | None`：按 `uncached_tokens` / `cached_tokens` /
    `cache_creation_tokens` / `completion_tokens` 分别计价，缺价项无法计价返回 `None`；
  - `project_budget(log, agent_id, *, prices=None) -> BudgetLedger`：从日志重算
    已用步数（`AssistantMessageEvent` 计数）、token（`Usage` 合计）、成本；
    纯函数、不看时间/随机数；
  - `stop_reason(ledger, budget, ..., consecutive_truncations=0) -> str | None`：
    返回 `max_steps` / `max_tokens` / `max_cost` / `consecutive_truncations` 或 `None`；
- `types.py`：`Budget` 增 `max_cost: float | None = None`（并同步 `AgentSpec` 默认）；
- `model/chat_completions.py`：核实 `parse_usage` 的 `cache_creation_tokens` 口径
  （`prompt_cache_miss_tokens` 是"未命中"不是"缓存创建"）——修正或显式标注；
- 测试：`tests/test_budget_ledger.py`。

## 四、验收标准

- 三种上限各一个用例（未达不触发 / 达到触发）；
- 成本按缓存拆分分别计价（构造 `Usage` 反例证明不是简单 `total_tokens × 单价`）；
- 无价目表时 `cost_of` 返回 `None`、不设成本上限；
- **重放日志结论相同**（换一份日志对象重算账本逐项相同）；
- `stop_reason` 纯函数、确定性；
- `loop.py` 行数不变；1082+ 零回归；`basedpyright` 0 error / 0 warning。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 成本口径错导致算钱错 | `uncached = prompt - cached`；`cache_creation` 口径核实并写注释/测试 |
| 无价目表却硬算钱 | `PriceTable` 全 `None` 时返回 `None`；缺任一价项也返回 `None` |
| 账本放内存、恢复后丢 | `project_budget` 从日志重算，不放内存 |
| 价目表拍脑袋 | 全部标注"配置项、缺省不启用；单价由用户提供，非内置价目表" |
