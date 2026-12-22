# M2-4 · 恢复：读日志再投影

> 生命周期：M2 阶段结束时删除。结论回写 `docs/10-concepts/04-session-log.md` 与 `docs/30-guide/debugging.md`。

## 一、目标

让"接着上次聊"成立，并把恢复变成一次不变量校验。

## 二、依赖

M2-2（落盘）+ M2-3（会话身份）。

## 三、交付物

新增 `src/meteor/context/recovery.py`：

- `restore_agent(info, *, model, tools, events) -> AgentHandle`：读日志 → 建 `AgentHandle`
  （用 `FileSessionLog`）→ 返回可直接继续对话的句柄；
- `validate_log(events) -> list[str]`：**逐条报告问题而不抛异常**：
  1. `seq` 从 1 起严格连续；
  2. 每个 `AssistantMessageEvent` 的 `tool_calls` 都有配对的 `ToolResultEvent`（零悬空 `tool_call_id`）；
  3. 每个 `TurnStartedEvent` 都有配对的 `TurnFinishedEvent`；
  4. `agent_id` 血缘自洽（`parent_id` 指向的事件存在且时间更早）。

## 四、验收标准

- **恢复后投影等价**（M2 的核心承诺）：多轮多工具会话 → 落盘 → 新进程读回 →
  投影出的 `ModelRequest` 与原进程逐字段相同；
- 恢复后可直接 `add_user_message()` 继续对话，新事件 `seq` 接在末尾；
- `validate_log()` 能检出：悬空 `tool_call_id`、缺 `TurnFinishedEvent`、`seq` 断号——各有独立用例；
- `validate_log()` 对健康日志返回空列表。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 恢复不做校验，把脏数据喂给模型 | `validate_log` 是恢复的必经步骤，不是可选工具 |
| 校验过严导致合法日志被拒 | 校验只报告不抛异常，由调用方决定是否继续 |
| 投影漂移（恢复后与原进程不同） | 逐字段相等断言，这条失败就意味着 M2 没完成 |
