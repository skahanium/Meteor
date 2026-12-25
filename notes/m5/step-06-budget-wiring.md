# M5-6 · 预算接线与超限收尾 + 连续截断熔断

> 生命周期：M5 阶段结束时删除。结论回写 `docs/10-concepts/06-reliability.md` 与
> `docs/40-reference/events.md`。

> **状态：已完成**（2026-12-25）。落地：`config.py` 增 `max_tokens` / `max_cost` /
> `pricing`（`[pricing]` 的 `input`/`cached`/`cache_creation`/`output`，单位每百万 token；
> 缺档时 `cost_of` 返回 `None`、`max_cost` 不生效；CLI `--max-tokens` / `--max-cost`，环境变量
> `METEOR_MAX_TOKENS` / `METEOR_MAX_COST`）；`app/session_wiring.py` 把三维度预算 +
> 价目表透传到新建/恢复/分叉（`resume_session` / `resume_latest_session` / `fork_session` /
> `start_new_session` 与 `restore_agent` / `fork_agent` 显式传 `prices`）；`agent/budget.py`
> 增 `check_stop_detail` / `check_stop` / `finish_budget_stop`；`loop.py` 删掉
> `_check_budget`，轮首与每步落账后各判定一次（单步超限不再滞后到下一轮），超限时
> 配对未执行工具的错误结果、写 `BudgetExhaustedEvent`、保留 `RunResult.text`；
> 连续截断阈值 3（**拍的，待实测调整**）由 `count_consecutive_truncations` 从日志纯函数算
> （按本轮计、新轮清零）。`loop.py` 291 → **288 行**。专项测试 33 个
> （`tests/test_budget_wiring.py`，真实 `run_agent` 端到端 + CLI 配置优先级 + 恢复/分叉
> 保留预算/价目表回归）；全套 1299 passed / 2 skipped。

## 一、目标

把 M5-5 的账本**接进产品路径**：config/CLI/会话全链路接线；`max_tokens` / `max_cost`
按**会话累计**（从日志投影），`max_steps` 保持**每轮**；超限时记 `BudgetExhaustedEvent`
并保留已产出文本；连续截断（`finish_reason == "length"`）达到阈值时熔断。
同时把 `_check_budget` 从 `loop.py` **外提**到 `agent/budget.py`，给 M5-7 的
`try/finally` 腾行数。

## 二、依赖

**M5-5**（反常依赖，加粗留痕）：不先有账本，外提 `_check_budget` 就没有落点，
`loop.py` 也没有余量加 M5-7 的清理。**不依赖** M5-3/4。

## 三、交付物

- `config.py` + `app/cli.py` + `session_wiring.py`：
  `max_tokens`（`--max-tokens`）、`max_cost`（`--max-cost`）、价目表（`config.toml` 的
  `[pricing]`：`input` / `cached` / `cache_creation` / `output`，单位每百万 token）；
  全缺省 = 不启用对应上限；
- `agent/budget.py`：`check_stop(agent, turn_steps, turn_usage, events, prices)` 统一判定
  `max_steps`（每轮）/ `max_tokens`（会话累计）/ `max_cost`（会话累计）/
  `consecutive_truncations`（阈值 3，**拍的，待实测调整**）；
- `loop.py`：`_check_budget` 替换为外提调用；超限收尾 `_finish(..., budget_stop, ...)`
  保留 `reply_msg.text`，并记 `BudgetExhaustedEvent`；连续 `length` 计数由循环外
  纯函数从日志算（不在循环里存状态）；
- 测试：`tests/test_budget_wiring.py`（真实 `run_agent` 端到端 + 配置优先级）。

## 四、验收标准

- 三种上限在**真实循环**里各一个端到端用例：`BudgetExhaustedEvent` 写入、`finish_reason`
  为对应值、`RunResult.text` 保留已产出文本（不再是空串）；
- `max_steps` 仍每轮（既有 case 零回归）；`max_tokens` 改会话累计（旧用例语义**明确更新**）；
- **连续截断熔断**：连续 3 次 `length` 后停止，`finish_reason="consecutive_truncations"`；
  中间成功一次则计数清零（纯函数从日志算）；
- `loop.py` **≤ 300 行**（外提后应更短）；
- **恢复/分叉保留预算配置**（价目表、`max_tokens`、`max_cost`）——回归用例；
- 1082+ 零回归；`basedpyright` 0 error / 0 warning。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 改 `max_tokens` 语义破坏既有契约 | 文档写明"每轮 → 会话累计"；既有用例语义更新并保留旧行为注释 |
| 循环里存熔断状态违反确定性 | 连续截断计数由纯函数从日志算（同 M4 租金） |
| 价目表配错单位（每 token vs 每百万） | 配置名写 `*_per_million`；文档与校验报错写明单位 |
| 恢复/分叉丢预算配置 | 显式传 `Budget` + `PriceTable`；两处回归用例（M4 教训） |
