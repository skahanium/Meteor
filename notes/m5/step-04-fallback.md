# M5-4 · 降级：备用模型 / 端点

> 生命周期：M5 阶段结束时删除。结论回写 `docs/20-design/decisions/0019-retry-fallback-budget.md`。

> **状态：已完成**（2026-12-24）。落地：`model/fallback.py`（`FallbackTarget` / `FallbackEndpoint` /
> `FallbackProvider`）；`config.py` `fallback_models` + CLI `--fallback-model`（可重复）；
> `app/model_wiring.py` 按顺序构造备用 `ChatCompletionsProvider` 并复用重试策略；
> 降级回调写 `ModelDegradedEvent`，未配置时零降级。专项测试 16 个（`tests/test_m5_fallback.py`）
> 与接线端到端 21 个（`tests/test_m5_model_wiring.py`）；全套 1230 passed / 2 skipped。

## 一、目标

重试耗尽后不直接死：按**显式配置**的备用模型/端点再试一次，并在日志里记一条
`ModelDegradedEvent`（从哪个模型降到哪个、为什么、试了几次）。不自动降级到
更弱模型、不自动改工具表——降级的目标由用户配置决定。

## 二、依赖

M5-3。**不依赖**预算与快照。

## 三、交付物

- `src/meteor/model/fallback.py`：`FallbackProvider(primary, fallbacks, *, on_degraded=None)`；
  `stream()` 先走 `primary`，其 `ModelError` 耗尽（重试由内层处理）后依次尝试
  `fallbacks`；每次切换回调 `on_degraded(from_model, to_model, reason, attempts)`；
  全部失败抛**最后一个** `ModelError`（保留原始失败原因在消息里）；
- 降级目标类型：`FallbackTarget(model: str, base_url: str | None = None, api_key: str | None = None)`，
  由接线处构造对应的 `ChatCompletionsProvider`（同层，不引入新协议）；
- `config.py` 增 `fallback_models: tuple[str, ...] = ()`（空 = 不降级）与
  `--fallback-model`（可重复）；`session_wiring` / `cli.py` 装配；
- 降级事件由 `agent/app` 注入的 `on_degraded` 写 `ModelDegradedEvent`。

## 四、验收标准

- 主模型重试耗尽 → 备用成功（抓包证明第二个端点收到请求）；日志有 `model_degraded`；
- 所有目标都失败：抛出最后一个 `ModelError`、尝试次数与降级事件如实；
- 未配置 `fallback_models` 时与 M4 行为**逐字一致**（零回归）；
- 备用端点同样绕过系统代理、支持取消（取消不重试、不降级）；
- `loop.py` 行数不变；架构守卫仍过；1082+ 零回归；`basedpyright` 0 error / 0 warning。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 降级掩盖主故障 | 记 `ModelDegradedEvent`（`from_model`/`to_model`/`reason`/`attempts`），前端可查 |
| 配置了坏备用端点 | 校验 `fallback_models` 非空字符串；失败按"全部失败"处理并带原因 |
| 取消被当成主模型失败触发降级 | 显式不捕获 `CancelError`/`CancelledError` |
| 多备用端点顺序不确定 | 按配置顺序依次尝试；文档写明顺序语义 |
