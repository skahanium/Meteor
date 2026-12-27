# M7-8 · 写隔离·工程档：git worktree

> 生命周期：M7 阶段结束时删除。结论回写 `docs/20-design/decisions/0024-write-isolation.md`（定稿依据）、`docs/20-design/boundary.md`、`docs/30-guide/debugging.md`（查 worktree 问题）。

> **状态：** 探路已完成（M7-1），本施工单的二·五节按实测写死；下面状态块在实现时回填。
> 落地：待填 | 新增测试：待填 | 与施工单不同的地方：待填 | 局限：待填

## 一、目标

落 ADR-0004 的**工程档**：子智能体要独立改代码并自跑测试验证时，
基于当前 `HEAD` 创建独立 `.meteor/worktrees/<agent_id>/`，**边界收窄到该 worktree**，
完整副本互不干扰。

本步是**反常依赖**的一步：依赖 M7-1 的探路结论（合并策略、孤儿回收、脏改动）。
若探路判定不可行，本步退化为"只做默认档 + 工程档留作条件步骤"，在总计划、施工单与
状态块三处留痕。

## 二、依赖

M7-7（默认档）+ **M7-1（探路）**——探路已跑完（`notes/m7/spike-surface.md`，16 条用例），
**工程档保留**，下列约束按实测写死。

## 二·五、探路已定下的实测约束（照此实现，不要再试）

- **创建**：`git worktree add -b meteor/<agent_id> <path> HEAD`——必须带 `-b`（不给 commit-ish 会按路径
  basename 建分支，给 `HEAD` 是游离头——W1）；分支名必须唯一（同名 `-b` 退出码 255——W2）；
  目标路径已存在必须先回收（W7）；零 commit / 非 git 目录失败（W5 / W6）——创建前检查并给出可读原因或降级；
- **路径**：`.meteor/worktrees/<id>/` 必须进 `.gitignore`（`git status` 会当未跟踪）；
  `clean -fdx` 跳过嵌套仓库、`clean -ffdx` 会删掉（W3）——**禁止在主工作区跑 `git clean -ffdx`**；
- **主工作区脏**：子 worktree 只看得到 `HEAD`（未跟踪 / 被忽略 / 未提交改动都不在——W4）→ 拒绝创建（D8）；
- **合并**：`git add -N`（新文件默认不进 diff——W9 / W16）→ `git diff --binary HEAD`（不带 `--binary`
  丢二进制且整批原子失败——W10）→ 主工作区 `git apply`；失败 = 冲突、不静默覆盖；
  **不用朴素拷贝**（静默覆盖 + 复活删除 + 带缓存——W9）、**不用 cherry-pick**（要子智能体先提交）；
- **子智能体不提交**（在 worktree 里 `git add`/`commit` 要写主仓库 `.git`——W8）；
- **回收**：`unlock` → `prune` → `branch -D` 三步、**顺序敏感**（W12）；`remove` 对脏 worktree 要 `--force`（W13）；
- **成本**：完整检出（500×2KB → 74 ms / 约 1000 KB——W15），大仓库记进局限，不做复用；
- **并发安全**（W14）：两个 `worktree add` / 两个并发 `commit` 都成功。

## 三、交付物

- worktree 创建（基于 `HEAD`；**主工作区有未提交改动时拒绝并告知**，D8——不自动 stash；
  `-b meteor/<agent_id>`、`.gitignore`、创建前检查见二·五）；
- 子智能体边界收窄到 worktree（接 M7-4 的收窄器）；
- 合并：父智能体审查后显式执行——**`git add -N` → `git diff --binary HEAD` → `git apply`**（唯一路）；
- **非 Git 仓库自动降级**为默认档并明确告知父智能体；
- 清理生命周期：父合并或放弃后清理；**孤儿 worktree 回收**（`unlock` → `prune` → `branch -D`，父崩溃 / 会话中断后）；
- 回传里的改动清单 = diff 摘要 / commit 引用 + 验证结果；
- 测试：`tests/test_m7_write_isolation_worktree.py`。

## 四、验收标准

- 子智能体在 worktree 里改代码并**自跑测试通过**，主工作区**没有**它的改动；
- 父智能体合并后主工作区出现改动，且合并是**显式**动作（有事件 / 有记录）；
- 非 Git 仓库降级为默认档并**告知**父智能体（不是静默）；
- **孤儿回收有专门用例**：父智能体异常退出后 `.meteor/worktrees/` 不留孤儿
  （照 M6-13 修的进程泄漏与 M5-8 的目录加固的同类教训）；
- 脏改动场景按 D8 拒绝并给出可读原因；
- 真实 `run_agent` 端到端 + 恢复 / 分叉回归；2109 零回归；`basedpyright` 0/0。

- **通用六项全绿**：真实 `run_agent` 端到端、恢复 / 分叉回归、`basedpyright` 0 error / 0 warning、
  `loop.py` ≤ 300（且 `< 291`）、架构守卫全过（条数同步 `development.md`，有元测试守）、2109 基线零回归。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 探路判定不可行 | 退化为条件步骤，三处留痕；不硬写 |
| 合并冲突 | 合并由父智能体显式执行并可失败；冲突时不静默覆盖 |
| 孤儿 worktree | 回收策略必须在会话关闭与异常路径都跑（M5-8 / M6-13 的教训） |
| worktree 与 spill / 快照目录 | 会话私有的 `tmp/<id>` 与 `snapshots/<id>` 不进 worktree；写前快照的路径语义要写清 |
| 子智能体自跑测试会写 worktree 里的缓存 | `.pytest_cache` / `__pycache__` 落在 worktree 里，合并时**不要**把它们带进主工作区（清单从目录扫描得出，但要有排除规则） |
