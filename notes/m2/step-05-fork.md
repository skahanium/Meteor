# M2-5 · 分叉：从某条事件起投影另一条路径

> 生命周期：M2 阶段结束时删除。结论回写 `docs/20-design/decisions/0017-session-storage-and-fork.md`。

## 一、目标

把 ADR-0008 的"分叉 = 换一种投影方式"落成代码，且**不复制不改写**原日志。

## 二、依赖

M2-3（会话身份）+ M2-4（恢复与校验）。

## 三、交付物

新增 `src/meteor/context/fork.py`：

- `ForkPoint`：按 `seq` 或按"第 N 条用户消息"定位分叉点，解析成"到此为止的事件前缀"；
- `ForkView(events, up_to_seq)`：**只读视图**，实现 `EventLog` 协议的读侧（`events_for` / `all_events`），
  `append()` 明确抛 `NotImplementedError`——分叉视图不能写，写就意味着改写历史；
- `fork_agent(base, fork_point, *, new_session=True) -> AgentHandle`：用 `ForkView` 建新句柄；
  若 `new_session`，把前缀**复制**进一个新会话目录（原日志一字不动），后续写入新日志。

## 四、验收标准

- 分叉后的投影与"在原日志上截断到该点"逐字段相同；
- **分叉写入不修改原日志文件**（用文件内容哈希断言）；
- `ForkView.append()` 抛 `NotImplementedError`；
- 分叉点越界（`seq` 大于最大事件 / N 超过用户消息数）报清晰错误；
- 分叉出的新会话自身可再恢复、可再分叉。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 复制前缀时漏事件 / 顺序错 | 复制后跑 `validate_log`，与原前缀逐条比对 |
| 误改原日志 | 文件哈希断言；原日志以只读方式打开复制源 |
| 分叉视图被误当可写日志 | `append()` 明确抛错而不是静默接受 |
