# M5-2 · 记账事件：重试、降级、预算、快照与撤销

> 生命周期：M5 阶段结束时删除。结论回写 `docs/40-reference/events.md` 与
> `docs/20-design/decisions/0008-log-is-source-of-truth.md`（如涉及）。

> **状态：已完成**（2026-12-24，同日审查修复）。落地：`types.py` 五个新持久化事件（`ModelAttemptEvent` /
> `ModelDegradedEvent` / `BudgetExhaustedEvent` / `SnapshotEvent` / `UndoEvent`）+
> `SideEffectEvent.snapshot_ref` + 三个解码辅助（`_require_path` / `_require_bool` / `_optional_str`）；
> 事件字典与 ADR-0018 修订回写。审查修复：`reversible=True` 必须带非空 `snapshot_ref`（构造与解码期都拦）、
> `UndoEvent` 字段改为必填不静默填默认。`tests/test_m5_events.py` 29 个用例，全套 1141 passed / 2 skipped。

## 一、目标

给 M5 的五个动作各一个**可落盘、可重放**的事件位置：重试尝试、降级、预算耗尽、
写前快照、撤销。全部**不投影进模型上下文**（审计/内部信号），
`LOG_FORMAT_VERSION` 保持 1（纯增量）。

## 二、依赖

M5-0。**不依赖** M5-1——可以并行；事件只定义与编解码，不依赖假模型故障。

## 三、交付物

`src/meteor/types.py` 新增 5 个持久化事件（全部 `kw_only=True`、`event_type` 自描述）：

- `ModelAttemptEvent`（`model_attempt`）：`attempt: int`（从 1 起）、`max_attempts: int`、
  `delay_ms: int = 0`、`error_kind: str = ""`、`status_code: int | None = None`；
- `ModelDegradedEvent`（`model_degraded`）：`from_model: str`、`to_model: str`、
  `reason: str`、`attempts: int`；
- `BudgetExhaustedEvent`（`budget_exhausted`）：`limit: str`（`max_steps` | `max_tokens` |
  `max_cost` | `consecutive_truncations`）、`used: int`、`limit_value: int`；
- `SnapshotEvent`（`snapshot`）：`tool_call_id: str`、`path: Path`、`ref: str`、
  `existed: bool`、`bytes_before: int`；
- `UndoEvent`（`undo`）：`restored: tuple[int, ...]`（被撤销的 `side_effect` 序号）、
  `skipped: tuple[int, ...]`、`paths: tuple[Path, ...]`、`reason: str`。

已有事件扩展：

- `SideEffectEvent` 增 `snapshot_ref: str | None = None`（默认值，旧日志兼容）；
- `event_from_dict()` 为 5 个新事件各加显式解码分支；`SideEffectEvent` 分支加
  `snapshot_ref`（可为 null）；`EVENT_REGISTRY` / `LogEvent` 联合类型同步；
- 投影隔离测试：5 个新事件与 `SideEffectEvent` 都不进模型上下文。

## 四、验收标准

- **往返无损**：5 个新事件字段全非平凡时 `event_from_dict(e.to_dict()) == e`；
- **类型保真**：`Path` / `tuple` 读回仍是 `Path` / `tuple`（与 M4 `paths` 同款断言）；
- **不投影进模型上下文**：每个新事件都有一个"投影不出现在 `messages` 里"的用例；
- **旧日志兼容**：缺 `snapshot_ref` 的 `SideEffectEvent` 能解码（默认 `None`）；
- `validate_log()` 对含新事件的日志仍返回空列表；
- 1082+ 零回归；`basedpyright` 0 error / 0 warning。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 忘了加 `event_from_dict` 分支 | 验收标准点名；往返测试是 M2 留下的资产 |
| 新事件被当成不可逆副作用参与配对 | `validate_log` 按 `isinstance` 精确匹配；加反例用例 |
| `UndoEvent` 被误以为要改写历史 | 文档串写明"只追加，原事件一条不改"；测试断言前缀逐字不变 |
| 字段命名与既有风格不一致 | 全部小写 snake_case、`tuple` 顶层字段显式还原 |
