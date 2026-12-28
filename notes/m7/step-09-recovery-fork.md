# M7-9 · 多智能体的恢复与分叉

> 生命周期：M7 阶段结束时删除。结论回写 `docs/20-design/decisions/0023-agent-tree-and-delegation.md`、`docs/20-design/decisions/0017-session-storage-and-fork.md`（修订）、`docs/10-concepts/04-session-log.md`、`docs/30-guide/debugging.md`（查恢复 / 分叉一节）。

> **状态：** 完成（2026-12-28）——恢复 / 分叉按日志血缘重建整棵句柄树并沿父链装配；`validate_log` 四条加强不变量；子树 `ForkPoint`；`tests/test_m7_recovery_fork.py` 28 用例，全量 2418 passed / 3 skipped。
>
> **对照检查补修（2026-12-28）**：恢复出的非根智能体直接续写时由父链托管 turn（`tree.open_turn` 补 `host-…` 边界、`cleanup.close_host_turns` 逆序收尾，正常委派不多出边界，被取消时也收尾）；`parent=` 传入时返回的 `handles` 不再覆盖调用方已有的句柄表；恢复的子智能体沿用会话预算与父的提示段；`undo_session(agent_id=非根)` 追加的事件带父指针。测试增至 28 用例。

## 一、目标

恢复与分叉现在是**单智能体**的，而且会**丢血缘**：`agent/recovery.py:196-212` 构造句柄时
不传 `parent_id`（默认 `None`），也不传父链上的 `engine` / `approver` / `sandbox` / `hooks` / `mcp`；
`agent/fork.py` 同样；`ForkPoint` 只有 `at_seq` / `before_user_message`，没有"按子树分叉"。

本步把它们补成多智能体正确的：

1. 恢复 / 分叉**保留 `parent_id` 与父链装配**（否则恢复出来的子智能体既没有血缘、
   也没有判定与钩子）；
2. `validate_log` 补**多智能体加强不变量**（深度、非根必填父指针、无环、turn 嵌套）——
   现有的四条（`seq` 连续 / 按 agent 配对 / 按 agent 配 turn / 血缘自洽）是底座；
3. 子树 `ForkPoint`。

## 二、依赖

M7-6（inbox 与血缘补齐）。

## 三、交付物

- `restore_agent` / `fork_agent` 传 `parent_id` 与父链装配（`engine` / `approver` /
  `sandbox` / `hooks` / `mcp` 沿树继承）；
- `context/fork.py` 新增子树 `ForkPoint`（按智能体 / 子树分叉）；
- `context/recovery.py` 的 `validate_log` 补加强不变量：深度 ≤ `max_depth`、
  **非根智能体必须带 `parent_id`**、无环（现在只查自指）、子 turn 必须嵌在父 turn 内；
- 测试：`tests/test_m7_recovery_fork.py`。

## 四、验收标准

- 恢复后子智能体事件的 `parent_id` 正确，父链上的判定与钩子照常生效（**不是**恢复成裸句柄）；
- 分叉保留**整棵树**（子智能体事件不被 `agent_id` 过滤掉），且新分支的血缘自洽；
- 违反任一加强不变量的日志被**拒绝并给出可读原因**（不是静默接受）；
- 旧日志（无 `parent_id` 的单智能体日志）继续可恢复；
- 真实 `run_agent` 端到端 + 恢复 / 分叉回归；2109 零回归；`basedpyright` 0/0。

- **通用六项全绿**：真实 `run_agent` 端到端、恢复 / 分叉回归、`basedpyright` 0 error / 0 warning、
  `loop.py` ≤ 300（且 `< 291`）、架构守卫全过（条数同步 `development.md`，有元测试守）、2109 基线零回归。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 加强不变量拒绝旧日志 | 旧日志走兼容分支（单智能体日志没有子智能体，不适用新不变量） |
| 全树共用一个 `seq` | 保持不变；分叉复制前缀时整棵树一起复制 |
| 恢复丢装配 | 装配沿树继承，与 `_handle_fork` 的"新分支要重装什么"模板同款 |
| 分叉成本随树变大 | 如实记录；不做"只分叉一个子树"的优化（那是本步的子树 ForkPoint 之外的选项） |
