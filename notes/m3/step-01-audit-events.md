# M3-1 · 判定与审批的记账事件

> 生命周期：M3 阶段结束时删除。结论回写 `docs/20-design/decisions/0008-log-is-source-of-truth.md`
> （新增事件如何保持往返等价）与 `docs/40-reference/`（事件类型字典，M3 结束时一并补齐）。

> **状态：已完成**（2026-12-22）。落地：两个事件 + 解码分支 + 3 个辅助函数；
> 新增 19 个测试（566 passed / 2 skipped），`basedpyright` 0 error / 0 warning，
> 架构守卫 7 条全过，`loop.py` 仍 280 行。

## 一、目标

给"判定"和"副作用"各一个可落盘、可审计的事件位置。**先有记账，再有判定**——
否则 M3-3 接入判定时没有地方写结论，测试也无从断言"到底拦没拦"。

## 二、为什么放第一步

ADR-0006 要求记录四项：判定调用次数、结论、会话是否完成、是否有实际副作用。
后两项已有着落（`TurnFinishedEvent`、工具结果），前两项没有。
把记账放在最前面还有一个好处：M3-3 的故障注入测试可以直接断言
"日志里有 `verdict="error"` 的事件"，而不是靠读工具输出的文案。

## 三、依赖

M2 的事件编解码（`to_dict` ↔ `event_from_dict`、`EVENT_REGISTRY`、`LogEvent` 联合类型）。

## 四、交付物

### 1. `src/meteor/types.py` 新增两个**持久化事件**

- `PermissionDecisionEvent`：`tool_call_id` / `tool_name` / `action`（`read` | `write` |
  `exec` | `network` | `unknown`）/ `verdict`（`allow` | `deny` | `ask` | `error`）/
  `reason`（可读说明）/ `targets`（`tuple[str, ...]`，被判定与被批准的具体值）/
  `approver`（`str | None`）/ `duration_ms`；
- `SideEffectEvent`：`tool_call_id` / `tool_name` / `kind`（`file_write` | `file_edit` |
  `process_spawn`）/ `target`（路径或命令行摘要）/ `reversible`（`bool`，M5 用）。

### 2. 注册与编解码（**这一步有坑，见下**）

- 两者都加入 `LogEvent` 联合类型与 `EVENT_REGISTRY`；
- **`event_from_dict()` 必须为它们各加一个显式解码分支**：
  现有实现是按 `cls` 逐个 `elif` 分派的（`UserMessageEvent` / `AssistantMessageEvent` /
  `TurnStartedEvent` / …），**新事件不加分支会被"未知的多余字段"检查拒绝**——
  `targets` 这类字段会直接触发
  `事件 'permission_decision' 出现未定义的字段`，往返测试立刻红。
  这是 M2 定下的严格契约（"悄悄丢弃等于伪造历史"），M3 只能遵守，不能放宽；
- `targets` 是 `tuple`，**走顶层 `_serialize()` 编码成 JSON 数组，读回时必须显式 `tuple(...)`
  还原**——顶层字段不像 `metadata` 那样有 `__type__` 标签，靠的是解码分支自己写对；
- `LOG_FORMAT_VERSION` **保持 1**：新事件是纯增量、没有改任何已有事件的字段。

### 3. 明确不做什么

| 不做 | 理由 |
|---|---|
| 给 `ToolResultEvent` 加 `side_effects` 字段 | 改已有事件的字段会动 M2 的往返等价与旧日志兼容，新事件是纯增量 |
| 新增 `metadata` 类型标签 | 现有 `path` / `tuple` 两种够用；顶层字段靠解码分支还原 |
| 版本迁移 | 等真有第二个格式版本时再做 |
| 把判定事件做成流式事件（不落盘） | 记账是 ADR-0006 的硬要求，必须可恢复、可审计 |

## 五、验收标准

- **往返无损**：两个新事件在字段全非平凡时（含非空 `targets`）`event_from_dict(e.to_dict()) == e`；
- **旧日志仍可读**：M2 写出的日志（无新事件）读回行为完全不变；
- **不投影进模型**：`DefaultContextAssembler` 投影出的 `ModelRequest.messages` 不含任何
  判定/副作用事件——**审计数据不是上下文**（加一条专门的测试）。
  现有投影器只认 4 类事件（`UserMessage` / `AssistantMessage` / `ToolResult` / `HarnessMessage`），
  新事件天然被忽略，但要用测试锁死，而不是靠"应该会忽略"；
- **不破坏四条不变量**：`validate_log()` 对含新事件的日志仍返回空列表
  （已核对：`_check_tool_call_pairing` / `_check_turn_pairing` / `_check_lineage` 都是按
  `isinstance` 精确匹配，新事件既不参与 `tool_call_id` 配对、也不参与 turn 配对；
  只有 `seq` 连续性检查会覆盖它们——而那是日志本来就该保证的）；
- **注册完整性**：遍历 `LogEvent` 全部成员的既有测试仍然通过（`EVENT_REGISTRY` 与联合类型必须同步改）；
- **新事件不触发"未定义字段"报错**：构造一行缺 `targets` 的 `permission_decision`，
  断言得到的是"缺少必填字段"而不是"出现未定义的字段"；
- 零回归：547 个既有测试全绿。

## 六、风险与取舍

| 风险 | 应对 |
|---|---|
| 忘了加 `event_from_dict` 解码分支 → 往返失败 | 验收标准里点名这条；往返测试是 M2 留下的既有资产，会立刻抓到 |
| `targets` 读回变成 `list` 而不是 `tuple` | 解码分支显式 `tuple(...)`；往返断言用 `==`（`list != tuple`） |
| M2 代码读不了 M3 写的日志 | 属预期；ADR-0018 写明"M3 日志向后兼容 M2，反向不兼容"，版本号仍是 1 |
| 审计事件污染上下文、抬高 token 成本 | 装配器只投影 4 类事件；用测试锁死 |
| 判定事件太多淹没日志 | 一次工具调用最多一条判定事件；拒绝与失效也只写一条 |
| `verdict="error"` 被误当成"允许" | 枚举字面量 + 判定器只返回三种结论，`error` 只由管道在失效时写入 |
