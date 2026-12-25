# M5-7 · 中断清理：循环 finally、资源登记簿、spill 清理与信号

> 生命周期：M5 阶段结束时删除。结论回写 `docs/10-concepts/06-reliability.md` 与
> `docs/30-guide/debugging.md`。

> **状态：已完成**（2026-12-25）。落地：`loop.py` 加 `try/finally`（`agent/cleanup.py`
> 的 `abort_unfinished_turn` 幂等补齐 `TurnFinishedEvent(finish_reason="error")`、复位
> `status`/`active_tool_calls`、补齐当前轮已落账工具调用的配对错误结果，不吞原始异常）；
> `finish_reason=="length"` 去掉 `and tool_calls` 漏口（纯文本截断也继续，由连续截断熔断
> 兜底）；`agent/cleanup.py` 提供 `CleanupRegistry`（LIFO、失败隔离、一次执行、可反注册，
> 经 `CancelToken.on_cancel` 挂载；`AgentHandle.__post_init__`/`replace_cancel` 负责挂载与
> 换令牌重挂）与 `clear_spill_dir`（只删文件不递归）；`SessionStartup.close()` 执行登记簿 +
> 清空 spill + 关日志（中途取消不清 spill）；`app/turn.py` 增 `TurnSignals`：SIGTERM →
> 协作取消、二次 Ctrl-C → `escalate("强制中断")` + 取消当前任务，循环的 `CancelledError`
> 分支在令牌已取消时走协作收尾并返回 `RunResult`；工具结果落账外提
> `agent/tool_results.py`；`loop.py` 288 → **270 行**。专项测试 41 个
> （`tests/test_interrupt_cleanup.py`）；自查补分叉日志打开失败清理与审批输入任务取消。
> 全套 **1379 passed / 2 skipped**。

## 一、目标

堵住中断的三类漏口：① 任何异常/取消都补齐 `TurnFinishedEvent`、复位 `status` 与
`active_tool_calls`；② 会话关闭时清掉 spill 目录；③ 二次 Ctrl-C 强制取消、SIGTERM
也走协作取消。清理逻辑全部挂在循环外。

## 二、依赖

M5-6（`loop.py` 已因外提腾出余量）。**不依赖** M5-9/10。

## 三、交付物

- `loop.py`：给 `run_agent` 加 `try/finally`——任何未捕获异常（装配器/记账/注册表抛错）
  都补 `TurnFinishedEvent(finish_reason="error")`、`agent.status` 复位（`error`）、
  `active_tool_calls=()`；**不吞异常**（仍向上抛）。`finish_reason == "length"` 且
  **无 `tool_calls`** 也走截断保护（当前 `loop.py:84` 的 `and tool_calls` 漏口）；
- `agent/` 增资源登记簿（`CleanupRegistry` 或 `AgentHandle.cleanup`）：用
  `CancelToken.on_cancel` 注册清理回调（`on_cancel` 生产零使用，这是现成注册点）；
- `app/session_wiring.py`：`SessionStartup.close()` 调清理（清空 spill 目录内容、
  关闭日志）；`agent/fork.py` 失败路径清理已存在（核对不回归）；
- `app/turn.py`：`SIGTERM` → `cancel("SIGTERM")`；**二次 Ctrl-C** → 强制
  `agent.cancel.cancel("强制中断")`（仍走协作路径，补齐配对事件）；
- 测试：`tests/test_interrupt_cleanup.py`。

## 四、验收标准

- **异常不破坏不变量**：装配器/记账抛异常时 `validate_log(log.all_events()) == []`
  （有配对 `TurnFinishedEvent`）、`status == "error"`、`active_tool_calls == ()`；
- **截断保护补漏**：`finish_reason="length"` 且无 `tool_calls` 时也保护（不当作正常结束）；
- **spill 清理**：有 spill 文件的会话关闭后目录清空；无 spill 时关闭无副作用；
- **信号**：SIGTERM 触发协作取消；二次 Ctrl-C 强制取消且事件成对（端到端用例可注入假 handler）；
- 既有四条 `tool_call_id` 配对守卫仍过；`loop.py` ≤ 300 行；
- 1082+ 零回归；`basedpyright` 0 error / 0 warning。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| `finally` 吞掉异常或重复写 `TurnFinishedEvent` | 只在"未收尾"分支补；`finally` 幂等；测试断言只写一次 |
| 清理回调注册后泄漏 | 回调可反注册（`on_cancel` 返回 unsubscribe）；用完即反注册 |
| 清空 spill 目录误删其他文件 | 只清 `full_output_dir` 下的工具输出文件；不 `rmtree` 父目录 |
| 二次 Ctrl-C 仍丢尾部 | 仍走协作路径；局限在文档写明"极短窗口可能丢当前轮尾部" |
