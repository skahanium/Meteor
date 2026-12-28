# M7-12 · REPL 退役与命令迁移

> 生命周期：M7 阶段结束时删除。结论回写 `docs/20-design/decisions/0011-frontend-architecture.md`（修订：REPL 退役）、`docs/20-design/decisions/0003-python-and-dependencies.md`（移除 prompt-toolkit）、`docs/30-guide/testing.md`、`docs/30-guide/debugging.md`、根 `README.md`（前端说明）。

> **状态：** ✅ 已完成（2026-12-28）。`tests/test_m7_tui_commands.py` 26 用例；完成时全量 2457 passed / 3 skipped，对照检查后 2480 passed / 8 skipped；
> `basedpyright` 0 error / 0 warning；`loop.py` 290 行（< 291）；守卫 31 条全过（前端枚举 = `json_mode` +
> `stream_render` + `app/tui/**`）。`src/meteor/app/repl.py` 已删，`prompt-toolkit` 已从 `pyproject.toml` /
> `pdm.lock` / ADR-0003 库表移除，`app/permissions.py` 等处的注释已改正。结论已回写 ADR-0011（M7-12 修订）、
> ADR-0025（M7-12 落地）、README、开发 / 调试 / 测试指南、总览与解耦地图、术语表、`architecture.svg`。
>
> **覆盖对照表**（被删的 REPL 用例 → TUI 侧等价用例）：
>
> | 被删的 REPL 用例 | TUI 侧等价用例 |
> |---|---|
> | `test_app_cli::test_repl_runs_turns_snapshot_help_ctrl_c_and_exit` | `test_m7_tui_commands::TestRunAgentEndToEnd::test_turn_snapshot_help_ctrl_c_and_exit_over_http` |
> | `test_app_cli::test_repl_renderer_escapes_rich_markup_…` | `test_app_cli::test_stream_renderer_escapes_rich_markup_in_tool_and_error_events`（渲染器搬到 `stream_render.py`，用例留在原文件） |
> | `test_app_cli::test_repl_turn_completes_and_pairs_events` | `TestRunAgentEndToEnd::test_turn_completes_and_pairs_events` |
> | `test_session_wiring::TestReplSessionCommands`（`/sessions`） | `TestSlashCommands::test_sessions_lists_sessions` |
> | `TestReplSessionCommands`（`/fork` 切分支、新分支写新日志） | `TestSlashCommands::test_fork_switches_branch_and_new_branch_writes_new_log` |
> | `TestReplSessionCommands`（无 `session_info` 时 `/fork`） | `TestSlashCommands::test_fork_without_session_info_explains` |
> | `test_session_wiring::test_repl_fork_rebinds_renderer_and_writes_new_branch` | `TestSlashCommands::test_fork_switches_branch_and_new_branch_writes_new_log`（切分支后重接事件泵 + 写新日志） |
> | `test_session_wiring::test_cli_passes_session_info_and_state_dir_to_repl` | `test_session_wiring::test_cli_passes_session_info_and_state_dir_to_tui` |
> | `test_m1_review_fixes::test_repl_refuses_non_tty_stdin` | `TestNoTty::test_cli_without_tty_refuses_tui_and_points_to_prompt_mode` |
> | `test_m1_review_fixes::TestFrontendDecoupling`（REPL 渲染器不碰核心私有属性） | 同名类改为检查 `json_mode` / `app.turn` 不加载 Textual；私有属性与 `FileSessionLog` 字面量由架构守卫（按 glob 覆盖 `app/tui/**`）与 `test_m7_tui_skeleton::test_tui_reads_only_public_core_api` 守 |
> | `test_undo_end_to_end::TestReplUndo`（`/undo` 还原 + 记事件） | `TestSlashCommands::test_undo_restores_file_and_records_undo_event` |
> | `TestReplUndo`（用法错误不退出） | `TestSlashCommands::test_undo_bad_usage_keeps_session_alive` |
> | `test_m6_review_fixes::TestReplForkSharesMcpRuntime` | 改名 `TestTuiForkSharesMcpRuntime`，经 `fork_branch` 验证同一语义（共享、不拥有） |
>
> 施工单之外补上的：`/fork` 与 `/undo` 的用法错误各有解释、未知命令有提示、`/exit` 退出、
> 运行中退出不留悬空 `tool_call_id`。
>
> **对照检查补修（2026-12-28）**：回车提交时机（连续两行各自提交，`/exit` 不再被并进上一行）、
> 多行粘贴保留每一行、轮次运行中拒绝 `/undo` / `/fork`、命令异常写进通知区、切分支后旧分支在途
> 批次按 `epoch` 丢弃、面板 id 用单调序号、`-p` 取消有输出、成本上限提示进通知区；
> 另加默认跳过的真实伪终端冒烟 `tests/test_m7_tui_pty.py`（`METEOR_PTY_SMOKE=1` 显式执行）。

## 一、目标

路线图写的是"**前端换** Textual TUI"，本步兑现"换"：`app/repl.py` 退役，
`prompt-toolkit` 依赖移除，`meteor` 无 `-p` 时默认 TUI；**JSON 模式保留**（第二个消费者，
事件契约的验证者）。

REPL 现在承载的东西一样都不能丢：

- 斜杠命令 `/snapshot` `/sessions` `/fork <N>` `/undo [N]` `/help` `/exit`；
- **两态 Ctrl-C**（输入态清空当前行；运行态触发协作取消）；
- 审批器绑定取消令牌（新分支要换绑新令牌的实例）；
- `_handle_fork` 的"新分支要重装什么"模板（sandbox → hooks → mcp → permissions → approver）。

## 二、依赖

M7-11（TUI 四件套可用）。

## 三、交付物

- 斜杠命令迁到 TUI（`/snapshot` `/sessions` `/fork` `/undo` `/help`）；
- 两态 Ctrl-C 在 TUI 里等价可用（取消传得进来，不留悬空 `tool_call_id`）；
- 删 `src/meteor/app/repl.py`；`pyproject.toml` 移除 `prompt-toolkit`（`pdm.lock` 同步）；
- 迁 / 删 REPL 相关测试（`tests/test_session_wiring.py` 的 `_ScriptedSession` 用例、
  `tests/test_m1_review_fixes.py` 的 `run_repl` 用例）——**删之前先确认覆盖已在 TUI 侧**；
- **`TerminalApprover` 保留**（**不是**死代码）：`app/cli.py:598` 的 `-p` 非 JSON 单次模式
  仍然用它；只有 `repl.py:314` 的"分叉时换绑新令牌"那处随 REPL 一起退役。
  `app/permissions.py:11` 的 docstring（"只有 REPL 显式装 `TerminalApprover`"）要一并改正；
- 架构守卫的前端枚举从 `repl.py` 改成 `app/tui/**`；
- `README.md` 与各指南里"REPL"的说法统一改。

## 四、验收标准

- 斜杠命令在 TUI 里**全部可用**（每条一个用例）；
- 两态 Ctrl-C 的取消语义与 REPL 等价（有专门用例，含二次 Ctrl-C 强制中断）；
- **无 TTY 时有出路**（`-p` / `--json`），不是卡住或崩溃；
- 删掉的测试的覆盖已在 TUI 侧存在（列一张对照表）；
- 架构守卫仍全过（前端枚举已改）；2109 零回归；`basedpyright` 0/0。

- **通用六项全绿**：真实 `run_agent` 端到端、恢复 / 分叉回归、`basedpyright` 0 error / 0 warning、
  `loop.py` ≤ 300（且 `< 291`）、架构守卫全过（条数同步 `development.md`，有元测试守）、2109 基线零回归。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 删测试造成覆盖损失 | 先迁后删；每条被删的用例都要指到 TUI 侧的等价用例 |
| 依赖移除影响面 | `prompt-toolkit` 只被 `repl.py` 用；删前全仓 grep 确认 |
| 文档里 REPL 的说法散落多处 | 统一扫一遍（含 ADR-0011、README、指南、术语表） |
| 无 TTY 的默认行为变化 | `meteor` 不带 `-p` 时从"REPL 需要交互式终端"变成"TUI 需要交互式终端"，报错文案要同步 |
