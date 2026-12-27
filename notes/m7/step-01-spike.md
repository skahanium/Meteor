# M7-1 · 探路：git worktree 写隔离与 Textual 事件泵

> 生命周期：M7 阶段结束时删除。结论回写 `docs/20-design/decisions/0024-write-isolation.md`、`docs/20-design/decisions/0025-tui-frontend.md`（把探路结论写成决定），并收缩 M7-8 / M7-10 的范围。

> **状态：** 完成

> **落地：**
> - `notes/m7/spike_worktree.py`（约 900 行，16 条用例 W1–W16）：全部在 `tempfile.mkdtemp()` 的
>   临时仓库里跑，`finally` 整棵删掉；结束时自检本仓库 `git worktree list` **0 条残留**；
> - `notes/m7/spike_tui.py`（672 行，10 条用例 U0–U9）：headless `run_test()`，不写文件；
>   用独立临时 venv（textual 8.2.8），**未往项目依赖里加 textual**；
> - `notes/m7/spike-surface.md`（约 220 行）：16+10 条结论、**7 条否定性发现**、失败路径与退路、
>   收缩后的 M7-8 / M7-10 范围、复跑方式。

> **新增测试数与文件：** 探路步不写 `tests/`；两个脚本即证据（可复跑）。

> **与施工单不同需要说明的地方：**
> 1. 施工单说"三条以上否定性发现"——实际找到 7 条（详见 `spike-surface.md` 第三节）；
> 2. 探路发现 worktree 里的 `git add`/`commit` 会写**主仓库** `.git`（W8）——因此 M7-8 定下
>    "**子智能体不提交**，合并走 `git add -N` + `git diff --binary` + `git apply`"，而不是施工单里
>    并列的三种合并策略（拷贝 / apply / cherry-pick）；
> 3. worktree 脚本初版有 3 条结论与实测相反（`clean -fdx` 是否删嵌套仓库、`worktree add HEAD` 是
>    游离头、清单拷贝漏新文件），已按实测改写并留了反向验证；
> 4. TUI 脚本初版 U7 预设"`subscribe()` 跨线程会丢"，实测**没丢**——结论改成"没有文档保证、
>    选 `post_message` 是纪律"；
> 5. 顺手修了总计划现状表里的两处代码 docstring 断链（`testing/fake_mcp.py:7`、`sandbox/seatbelt.py:4`，
>    都指向已删的 `notes/m6/`）——改为指向 ADR-0021 / ADR-0022。

> **局限：**
> - 没测真实有 TTY 的交互运行（只测了 headless 与无 TTY 两条路）；
> - 没测大仓库（>500 文件）的 worktree 成本，只测了 500×2KB 的合成仓库；
> - Textual 只测了 8.2.8 一个版本；版本差异只能靠复跑发现；
> - 探路是原型（`QueueApprover` / `SpikeApp`），**不写进 `src/`**——正式实现在 M7-10 / M7-11。

## 一、目标

**先确认两件不确定的事，再写实现**——照 M6-1 的形态（探路步不写进 `src/`，产出结论 + 清单）。

1. **git worktree 写隔离**：`git worktree add` 基于 `HEAD` 的行为、主工作区有脏改动时会怎样、
   合并（拷贝产物 / 应用 diff / `cherry-pick`）各自适合什么场景、**孤儿 worktree 怎么回收**
   （父智能体崩溃或会话中断后 `.meteor/worktrees/<id>/` 会留下什么）；
2. **Textual 事件泵**：把 `EventStream`（同步 `add_listener` + 异步 `subscribe`）接到 Textual 的
   消息循环上，以及**非阻塞审批队列**（发请求 → 等回答）在 Textual 里怎么做才不卡界面。

探路失败时怎么办（预先说好，免得临场犹豫）：worktree 不可用 → M7-8 退化为"只做默认档 +
工程档留作条件步骤"；Textual 事件泵不可行 → M7-10 改为"REPL 保留为 `--plain`、TUI 延后"，
两条都要在总计划、施工单与状态块三处留痕。

## 二、依赖

M7-0（规划文档体系）。**不依赖**树线与写隔离线的其它步骤。

## 三、交付物

- `notes/m7/spike_worktree.py`：可复跑的 worktree 探路脚本（每条用例先在**无隔离**下跑一次做反向验证；
  只在 `tempfile.mkdtemp()` 建的仓库里操作，结束时整棵删掉）；
- `notes/m7/spike_tui.py`：Textual 最小骨架 + 事件泵 + 审批队列（**不写进 `src/`**）；
- `notes/m7/spike-surface.md`：坑清单（试过 / 没试过 / 结果），含三条以上**否定性发现**——
  M6-1 的价值正在于那三条（读不能做白名单、路径按解析后匹配、少放行一条就崩）。

## 四、验收标准

- 每条"做不到"的用例都有**无隔离反向验证**（否则"被拦住"可能只是命令本身失败）；
- 结论能**收缩范围**：明确写出 M7-8 与 M7-10 各要不要做、哪些子项可以砍；
- 探路脚本可复跑、不依赖外网、不留副作用（跑完 `git worktree list` 与临时目录都干净）；
- 失败路径的退路写进 `spike-surface.md` 与总计划（不临场决定）。

- **通用六项的适用面**：本步是探路步，**不写 `src/` 与 `tests/`**，所以 `basedpyright` / `loop.py` /
  零回归 / 守卫条数都不适用；适用的是"可复跑、不依赖外网、不留副作用"与"结论能收缩范围"。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 探路产出被当成实现 | 探路步**不写进 `src/`**；结论回写 ADR，实现另起一步 |
| worktree 在非 Git 仓库 | 探路里造一个非 Git 目录验证降级路径（ADR-0004 配套规则 3） |
| Textual 版本差异 | 记下实测版本；`pyproject.toml` 的依赖约束按实测写 |
| 探路拖太久 | 探路只回答"能不能"与"有哪些坑"，不追求把实现写完 |
