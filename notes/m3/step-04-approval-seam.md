# M3-4 · 审批接缝：`ask` → 人 → 一次性具体值

> 生命周期：M3 阶段结束时删除。结论回写 `docs/20-design/decisions/0018-permission-and-approval.md`
> 与 `docs/20-design/boundary.md` 的"审批"一节。

> **状态：已完成**（2026-12-22）。落地：`permission/approval.py`（协议 + `DenyAllApprover`）、
> `app/approver.py`（`TerminalApprover`，取消感知）、`app/permissions.py`（装配）、
> 管道审批路径 + 串行锁、CLI `--permission-mode`、REPL 装终端审批。
> 新增 65 个测试（审批 28 + 终端 18 + 装配 12 + CLI 5 + 守卫 2），共 724 passed。
> **发现并修掉两个真实缺陷**：① 内置工具未声明 `access`，边界内的读取也被询问
> （单元测试全绿，只有真实内置工具才暴露）；② 相对路径按进程 cwd 解析而非工作区，
> 边界形状会随 cwd 漂移。两者都已加回归测试。
> **反向验证**：注入"记住授权"后 `test_grants_do_not_leak_into_context` 立刻变红。

## 一、目标

让 `ask` 真的能问到人，并且**批准的是具体值、只对这一次有效**。
同时保证：**没有回答者、回答者出错、用户取消——一律拒绝。**

## 二、依赖

M3-3（管道已能产出 `ask` 结论）。

## 三、交付物

### 1. `src/meteor/permission/approval.py`

- `ApprovalRequest(tool_name, action, targets, reason)` 与 `ApprovalResponse(approved, targets)`；
- `Approver` 协议：`async def ask(request) -> ApprovalResponse`（解耦地图 #7：
  第二个实现是"无人值守规则"，所以这个接缝值得存在）；
- `DenyAllApprover`（默认，失败即关闭）；
- 审批超时由 `Approver` 自己负责，**管道不套 5 秒**（那是判定的超时，不是人的，D4）；
  `Approver` 实现可以自带超时；默认实现**永不等待**（`DenyAllApprover` 立即拒绝）；
- **记账拆成两个字段**（D4）：`decide_ms`（判定耗时）与 `approve_ms`（等人回答的耗时，
  无审批为 0）。混在一个 `duration_ms` 里，审计时无法区分"判定慢"和"人想得久"，
  M5 做预算分析也用得上；
- 批准后的 `targets` 收窄为**用户实际批准的那几个值**（用户可以只批准其中一部分），
  放进 `ToolContext.grants`，**不写回规则集、不落盘**。

### 2. `src/meteor/app/approver.py`（新增，注意放哪一层）

- `TerminalApprover`（终端交互）**必须放在 `app/` 而不是 `permission/`**：
  `permission/` 只定义协议，不认识终端；架构守卫会拦住反向依赖；
- 展示**规范化后的具体值**，选项只有"批准这一次 / 拒绝"，**没有"记住"**；
- 所有动态文本经 `rich.markup.escape`（既有约定）。

### 3. 管道侧

`ask` → 调 `Approver` → 批准则带 `grants` 执行；拒绝/异常/取消 →
返回错误结果块，写判定事件（`approver` 字段记下是谁答的）。

### 4. 并发

**同一批并行工具里的多个 `ask` 必须串行化**（用一把 `asyncio.Lock`），
否则终端提示会叠在一起、用户不知道自己批的是哪一次。
锁放在 `ToolContext` 里（一次批一个 `ToolContext` 家族）而不是全局单例。

### 5. 装配

- `app/session_wiring.py` 与 `app/cli.py`：新建 / 恢复 / 分叉三条路径都要能传入 `Approver`；
  **默认 `DenyAllApprover`**——无 TTY、`--json` 模式、CI 一律不弹窗；
- REPL 显式装 `TerminalApprover`；`create_agent()`（M1 的内存日志入口）也要能传，
  否则单次模式与 REPL 行为不一致。

## 四、验收标准

- `ask` → 终端批准 → 操作执行，且 `grants` 里**只有**被批准的具体值；
- 批准 `~/.config/app/foo.json` 后再碰 `~/.config/app/bar.json` → 重新 `ask`（**不扩大**）；
- 同一个工具调用重试一次 → **重新 `ask`**（不记住）；
- `DenyAllApprover`（无 TTY、CI、`--json` 模式默认）→ 拒绝且会话继续；
- 回答者抛异常 / 返回格式错误 → 拒绝、会话继续、日志有记录；
- 审批等待中 Ctrl-C → 取消即拒绝，循环补齐 `tool_call_id`，REPL 不崩；
  （已核对 `app/turn.py`：`run_turn_with_sigint` 把 SIGINT 映射成 `agent.cancel.cancel()`，
  取消会沿 `batch_cancel` 传到工具任务——审批等待必须监听同一个 `ctx.cancel`，不能自己 `await input()` 挡在外面）
- 并行批里 2 个 `ask` → 提示串行出现，顺序与 `tool_calls` 顺序一致；
- `decide_ms` 与 `approve_ms` 分别记账：判定快、等人久时两个数字差得很远（断言这一点）；
- **`read-only` 模式下的审批提示**（D1）：展示**完整命令文本**而不是摘要，
  并写明"只读模式下批准这个值不等于批准写"；
- 架构守卫：`permission/` 不导入 `app/`、`tools/` 不导入 `app/`（现有规则已覆盖）。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 批准被写成"记住这个选择" | 协议里就没有持久化选项；测试断言第二次仍要 `ask` |
| 把 5 秒判定超时套到人工审批 | 两个超时分开写进 ADR-0018；测试断言审批可以等超过判定超时 |
| 无 TTY 时卡住等待输入 | 默认 `DenyAllApprover`；只有 REPL 显式装 `TerminalApprover` |
| 提示注入把"批准"伪装成模型输出 | 审批提示只展示规范化后的具体值与工具名，不展示模型给的理由全文 |
| 审批阻塞整轮 | 属预期——人在思考。取消随时可用 |
| `TerminalApprover` 放错层导致反向依赖 | 放 `app/`；架构守卫加断言 |
