# M5-3 · 重试与退避：`model/retry.py`

> 生命周期：M5 阶段结束时删除。结论回写 `docs/20-design/decisions/0019-retry-fallback-budget.md`。

> **状态：已完成**（2026-12-24）。落地：`model/retry.py`（`RetryPolicy` / `RetryingProvider` /
> `should_retry` / `retry_delay` / `parse_retry_after` / `RetryAttempt`）；`config.py`
> `retry_max_attempts`（默认 3）与 `retry_base_delay`（默认 0.5）；`app/model_wiring.py`
> 负责构造模型栈并注入回调写 `ModelAttemptEvent`，恢复/分叉时重新绑定当前智能体。
> 专项测试 52 个（`tests/test_m5_retry.py`）；全套 1230 passed / 2 skipped。

## 一、目标

让模型调用的**可重试故障**在重试预算内自动恢复：429 / 408 / 5xx / 超时 / 连接失败 /
流式解析错误（**仅在尚未产出任何事件时**）。401/403/404 等不可重试错误立刻失败；
**取消绝不重试**（`CancelError` / `asyncio.CancelledError` 原样向上）。

## 二、依赖

M5-1（故障注入 + `ModelHTTPError.headers`）、M5-2（`ModelAttemptEvent`）。
**不依赖**循环改动——重试是同层 `ModelProvider` 装饰器。

## 三、交付物

`src/meteor/model/retry.py`：

- `RetryPolicy`（frozen dataclass）：`max_attempts: int = 3`、`base_delay: float = 0.5`、
  `max_delay: float = 30.0`、`jitter: float = 0.2`、`retry_on_status: tuple[int, ...] =
  (408, 429, 500, 502, 503, 504)`、`respect_retry_after: bool = True`；
- `RetryingProvider(inner, policy, *, on_attempt=None, sleep=None)`：
  `stream()` 包装 `inner.stream()`；重试判定纯函数 `should_retry(exc, policy)`；
  延迟函数 `retry_delay(attempt, policy, retry_after)`（指数退避 + jitter + `Retry-After` 优先）；
  `on_attempt` 回调（`attempt / max_attempts / delay_ms / error_kind / status_code`），
  由 agent/app 注入记 `ModelAttemptEvent`——**`model/` 不导入 `context/`/`agent/`**；
- `config.py` 增 `retry_max_attempts` / `retry_base_delay`（缺省策略；`max_attempts=1` 即关闭）；
- 接线：`app/session_wiring.py` / `cli.py` 构造 `RetryingProvider(ChatCompletionsProvider(...))`，
  并注入 `on_attempt` 写 `ModelAttemptEvent`。

## 四、验收标准

- 可重试：超时、连接失败、429、500 各有一个"首次失败 → 第二次成功"的用例；
  429 带 `Retry-After` 时延迟取它（不靠真实 sleep，注入 fake sleep）；
- 不可重试：401/403/404 立刻抛、**不调用第二次**；
- **零事件才重试**：注入"已产出 `TextDelta` 后失败"的场景，断言不重试、直接抛；
- **取消不重试**：`CancelError` / `asyncio.CancelledError` 原样透传、不消耗尝试次数；
- `on_attempt` 按每次尝试回调（次数正确），`ModelAttemptEvent` 写进日志；
- `loop.py` 行数不变；架构守卫仍过（`model/` 不导入 `context/`/`agent/`）；
- 1082+ 零回归；`basedpyright` 0 error / 0 warning。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 已流出 delta 后重试导致重复文本 | 零事件才重试；有反向用例 |
| 把取消重试掉 | 显式排除 `CancelError`/`CancelledError`；有专门用例 |
| 真实等待拖慢测试 | `sleep` 可注入；生产才用 `asyncio.sleep` |
| 重试把 4xx 当 5xx | 按状态码分类的纯函数 + 表驱动用例 |
| 无限重试烧钱 | `max_attempts` 硬上限；每次尝试记 `ModelAttemptEvent` |
