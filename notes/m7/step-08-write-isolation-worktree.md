# M7-8 · 写隔离·工程档：git worktree

> 生命周期：M7 阶段结束时删除。结论回写 `docs/20-design/decisions/0024-write-isolation.md`（定稿依据）、`docs/20-design/boundary.md`、`docs/30-guide/debugging.md`（查 worktree 问题）。

> **状态：** 完成

> **落地：**
> - `src/meteor/agent/worktrees.py`（新建）：`create_worktree`（`git worktree add -b meteor/<id> <path> HEAD`、
>   非 Git / 零 commit → `WorktreeUnavailable`、脏工作区按 D8 拒绝、目标残留先回收、`.meteor/`
>   忽略 / 本地 `info/exclude`、容器与叶子符号链接拒绝）、`collect_worktree_changes`（`add -N` +
>   `diff --no-renames --name-status HEAD`，排除 `.pytest_cache` / `__pycache__` 等）、`merge_worktree`
>   （只对清单内文件生成 `git diff --binary` 补丁 → 主工作区 `git apply --binary`；冲突原子失败、
>   保留 worktree；成功清理）、`discard_worktree`、`cleanup_worktrees`、`recover_orphan_worktrees`
>   （`unlock` → `prune` → `branch -D`）、`worktree_diff_stat` / `worktree_head_info`；
> - `src/meteor/agent/worktree_tool.py`（新建）：父智能体显式 `merge_worktree(child_id, action=merge|discard)`
>   工具（校验直接父关系、记录 `WorktreeEvent`）；`app/tool_wiring.py::default_tool_registry()` 装配在
>   `delegate` 之后；`tests/test_m7_delegate.py` 两格工具顺序断言同步更新；
> - `src/meteor/types.py`：新增 `WorktreeAction` / `WorktreeEvent`（`created` / `degraded` / `merged` /
>   `merge_failed` / `cleaned`；持久化事件、不投影进模型上下文、`LOG_FORMAT_VERSION` 仍为 1）；
> - `src/meteor/agent/inheritance.py`：`spawn_inherited_child` 支持 `git-worktree` 档——创建前预检
>   （深度 / id / 预算 / 边界收窄）、创建 worktree、把子边界收窄到 worktree（`workspace` 与
>   `write_root` 都是 worktree）、非 Git / 零 commit 自动降级为默认档私有目录并记
>   `WorktreeEvent(degraded)`；创建 / 继承失败回收 worktree 不留孤儿；
> - `src/meteor/agent/tree.py`：`check_spawnable` 预检抽取；`finish_child(discard_worktree=…)` /
>   `discard_subtree` 在父取消 / 异常结束时丢弃工程档 worktree；`agent/handle.py` 新增
>   `AgentHandle.worktrees`；
> - `src/meteor/agent/delegate.py`：`spec.boundary.write_isolation` 显式选择工程档（默认仍是私有目录；
>   只读父拒绝工程档）；`changes` 为 diff 摘要条目（嵌套子树工程档 + 默认档私有目录一并汇总）；
>   回传与 metadata 附 `write_isolation` / `worktree` / `branch` / `base_head` / `diff_stat`，
>   降级时附 `[写隔离降级]` 原因与 `degraded_from`；
> - `src/meteor/app/session_wiring.py`：`SessionStartup.close()` 增加 `cleanup_worktrees`；新建 / 恢复 /
>   分叉启动时 `recover_orphan_worktrees`；
> - `src/meteor/permission/engine.py` / `tools/bash.py` / `context/assembler.py`：写收窄拒绝理由区分
>   工程档 / 默认档；沙箱提示与子智能体 environment 段写明 worktree 可写目录、"不要 git commit"、
>   父用 `merge_worktree` 合并；
> - `tests/test_m7_write_isolation_worktree.py`（新建，68 个用例，10 个测试类，真实 git 仓库；
>   含回顾修复的 15 条回归用例与 Seatbelt 下的工程档端到端）；
>   `tests/test_event_codec.py` 补 `WorktreeEvent` 样例；`tests/test_architecture_guard.py` 第 31 条守卫；
>   `docs/30-guide/development.md` / `testing.md` / `debugging.md` / `boundary.md` / `overview.md` /
>   `10-concepts/03-tools.md` / `09-multi-agent.md` / ADR-0018 / 0023 / 0024 回写。

> **新增测试数与文件：** 68 个用例 / 1 个文件；零回归：**2395 passed / 3 skipped**
> （2325 + 50）；`basedpyright` 0/0；守卫 **31 条**全过（元测试同步）；`loop.py` 仍 **289 行**（未动）；
> `check_svg.py` 全过。

> **与施工单不同需要说明的地方：**
> 1. **合并入口是父工具 `merge_worktree`**：施工单写"父智能体审查后显式执行"，落成工具后父模型
>    在收到 delegate 回传（含 worktree 路径 / 分支 / diff 摘要）后显式调用；工具只允许派生该子
>    智能体的直接父调用；`action="discard"` 用于放弃；
> 2. **`.meteor/` 忽略回退到 `.git/info/exclude`**：施工单要求 `.gitignore`；用户仓库没有写
>    `.meteor/` 时不擅自改 `.gitignore`，改用仓库本地 `info/exclude`（同样是 git 忽略，不弄脏
>    主工作区）；
> 3. **子智能体不提交已落成检查**：系统提示写明"不要 git commit"；`merge_worktree` 若发现 worktree
>    HEAD 不是主工作区 HEAD 的祖先（子提交过）会拒绝合并；
> 4. **嵌套工程档会被收窄器拒绝**：工程档子边界是它的 worktree，再派工程档时 worktree 路径落在
>    根工作区的 `.meteor/worktrees/` 下、不在父边界工作区内；这是边界"永不更宽"的正确结果，
>    已在 debugging 文档写明；
> 5. **父异常结束丢弃 worktree**：`discard_subtree` → `finish_child(discard_worktree=True)` 在取消 /
>    错误路径清理；子自身出错 / 正常结束时**保留** worktree 给父审查（父可 merge 或 discard）；
> 6. **写前快照路径语义（D18）**：子智能体在 worktree 内的写入照常走根会话 `SnapshotStore`，
>    记录的是 worktree 里的实际路径（`.meteor/worktrees/<id>/...`），可被子智能体自己撤销；
>    父合并只改主工作区文件，不动快照目录与 worktree 之外的会话状态目录。

> **局限：**
> - 工程档是完整检出（W15：每个子一份磁盘与检出时间，大仓库线性增长；不做复用 / 缓存）；
> - 主工作区脏时拒绝创建（用户需先提交或暂存；不自动 stash）；
> - 合并冲突由父显式处理（`git apply` 原子失败、不改主工作区），harness 不做语义合并；
> - 子智能体不能提交，因此不能用 `cherry-pick`；
> - 非 Git 仓库 / 零 commit 降级为默认档，只能在回传里告知 + 记事件；
> - 第 1 级（无 OS 沙箱）下工程档 `bash` 与默认档同局限（逐条 ask）；
> - 同一工作区并发多会话时孤儿回收可能清掉另一会话尚未合并的 worktree。

## 〇、回顾修复（2026-12-27，M7-5～M7-8 复查一轮）

带怀疑重读委派 / 收件箱 / 两档写隔离后，用探针确认并修了 8 处（全部有回归用例）：

1. **混合档位被 D8 误拒**：仓库没忽略 `.meteor/`、同一会话先派默认档（目录里有文件）再派工程档时，
   `git status` 报 `?? .meteor/` → 被当成用户的脏改动。脏检查现在排除 `.meteor/`；
2. **工作区是仓库子目录时内容越界**：worktree 检出整个仓库，子智能体能读到工作区之外的文件。
   现在按 `WorktreeUnavailable` 降级并告知，不创建 worktree；
3. **子智能体名不能当分支名**：`fix: bug` 之类只有 git 原始报错；创建前 `check-ref-format` 预检；
4. **大改动集命令行超长**：`add -N` 改走 stdin；补丁按 200 文件分块 `diff` 后拼接（`git apply` 仍原子）；
   检出 / 应用补丁超时放宽到 300 秒；
5. **派生后半段失败留半成品**：引擎派生抛异常时子节点留在树上、worktree 与登记项都没回收。
   现在统一摘节点、记 `AgentFinishedEvent(error)`、丢弃 worktree、撤销登记；
6. **`record_event=False` 仍记 `WorktreeEvent`**：与 `AgentSpawnedEvent` 同开关；
7. **只读档位能借 `merge_worktree` 写主工作区**：工具声明为 `read`（路径不在参数里），
   只读父现在被显式拒绝；
8. **只读 + 工程档的请求**：直接拒绝（工程档需要写 worktree）。

**与总计划的一处偏差**：计划把"worktree 宽限期"列为待拍板的数字；实现里会话启动的孤儿回收
**没有宽限期**（立即回收）。这是有意的取舍——无主的 `meteor/*` 分支与未经审查的改动不可信——
代价是父进程崩溃后未合并的工作会在下次启动时丢掉。已写进 ADR-0024 的局限，待实测后再决定
是否加宽限期或"回收前导出补丁"。

**写明但没改的设计边界**：工程档子智能体只能再派**只读**孙智能体（默认档孙子的私有目录在它的
worktree 之外，收窄器拒绝）；合并并清理 worktree 后子再 `undo()` 不会回滚已合并到主工作区的改动。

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
