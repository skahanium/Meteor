# ADR-0024：两档写隔离——私有目录与 git worktree

> 状态：已定稿（M7-7 默认档与 M7-8 工程档均已落地；M7-16 收尾复核）
> 日期：2026-12-26（2026-12-27 修订：M7-7 默认档落地、M7-8 工程档落地；
> 2026-12-29 修订：两档的改动清单排除口径对齐——默认档原先会把 `__pycache__` 算进清单）

## 背景

多个智能体并发干活时**同时写同一个文件会怎样**？[ADR-0004](0004-multi-agent-first-class.md)
记着实测（TMerge）：多个智能体在同一工作区并发会产生一致性和争用问题。

Meteor 已经在架构上选了比 TMerge 简单的路（两档写隔离），但**代码里零痕迹**，
而且有三个实现问题没定：

1. **私有目录档的盲区**：子智能体改代码并自验证（改源码 → 跑 `pytest` → 修错）时，
   改动落在私有目录里、测试跑在主工作区上，**根本测不到它的改动**；
2. **worktree 基于 `HEAD`**：不含主工作区未提交的脏改动——要显式处理还是要求先提交？
3. **孤儿 worktree**：父智能体崩溃或会话中断后，`.meteor/worktrees/<id>/` 会留下什么、谁来收？

## 考虑过的方案

1. **只做私有目录**（一档）。问题：改代码自测的场景不成立——这正是子智能体最有价值的用途之一。
2. **TMerge 式合并**（fork 出的隔离环境 + 合并时重放廉价工具调用、复用昂贵模型回复）。
   实测比串行快 32% 且结果同样正确。问题：自研合并算法复杂度是另一个量级，
   ADR-0004 已把它列为"M7 之后"。
3. **两档：默认档私有目录 + 工程档 git worktree**（本 ADR 的选择）。
   `git worktree` 是成熟基础设施，结构上消除并发写冲突，
   甚至让工程档连"读到父节点半成品"的中间态问题也一并规避。
4. **worktree 创建时自动 `git stash`** 主工作区的脏改动。问题：stash 是有副作用的
   全局操作，父智能体可能正在写文件——自动 stash 等于替用户做决定。

## 决定

选 3 + 4 的反面（拒绝而不是 stash）。

**探路结论（M7-1 实测，16 条用例；探路脚本与原始记录随 `notes/m7/` 删除，结论如下）**

- **创建**：`git worktree add -b meteor/<agent_id> <path> HEAD`（必须带 `-b`：
  不给 commit-ish 会按路径 basename 自动建分支，给 `HEAD` 会检出游离头——W1）；
  同一个分支不能被两个 worktree 同时检出（W2）；零 commit 仓库（W5）、非 git 目录（W6）、
  目标路径已存在（W7）都会失败——**创建前必须检查并给出可读原因或降级**；
- **路径**：放在主工作区**之外**的风险是 `git clean -ffdx` 会删掉（`-fdx` 跳过嵌套仓库，
  `-ffdx` 才删——W3）；普通子目录会被 `-fdx` 直接删。结论：`.meteor/` 进 `.gitignore`，
  且**禁止在主工作区跑 `git clean -ffdx`**；
- **主工作区脏改动**：子 worktree 只看得到 `HEAD`，看不到父的未提交改动、未跟踪、被忽略文件
  （W4）——**拒绝创建并告知**（不自动 stash，D8）；
- **合并**：`git add -N`（新文件默认不进 `git diff`——W9 / W16）→ `git diff --binary HEAD`
  （不带 `--binary` 丢二进制且**整批原子失败**——W10）→ 主工作区 `git apply`；
  `apply` 失败 = 冲突，**不静默覆盖**（朴素拷贝会静默覆盖父的并发改动、复活被删文件、
  带进 `.pytest_cache`——W9）；**不用 `cherry-pick` 作默认合并**（要求子智能体先提交，
  就会去写主仓库 `.git`——W8：`add` / `commit` 需要写主仓库 `.git/worktrees/<name>/index.lock` 与
  objects）；**子智能体不提交**，只改文件，由父用 `add -N` + `diff` 合并；
- **回收**：`unlock` → `prune` → `branch -D` 三步，**顺序敏感**（元数据还在时删分支会失败——
  W12；`prune` 不删分支）；`worktree remove` 对脏 worktree 失败，要 `--force`（W13）；
  回收孤儿必须**先于**创建（W7）；
- **成本**：500 文件 2 KB 仓库 `worktree add` 74 ms、worktree 约 1000 KB（完整检出）——
  每个子智能体一份，大仓库上要有限制（W15）；
- **并发安全**：两个 `worktree add` / 两个并发 `commit` 都成功（W14）。

**默认档（私有目录）**

- 子智能体读工作区、**只写 `.meteor/agents/<agent_id>/`**；
- 适用：研究、代码审计、起草方案、生成独立文档；
- **不能**独立跑测试验证（只产材料，不改源码）；
- 回传的改动清单 = 相对路径清单（从目录扫描得出，**不靠模型自报**）。

**工程档（git worktree）**

- 基于当前 `HEAD` 创建 `.meteor/worktrees/<agent_id>/`，**边界收窄到该 worktree**；
- **能**独立跑测试验证（完整副本，互不干扰）；
- **主工作区有未提交改动时拒绝创建并告知**（不自动 stash）；
- 回传的改动清单 = diff 摘要 / commit 引用 + 验证结果。

**两档共用**

- **父智能体仍是唯一能写主工作区的角色**：合并由父审查后显式执行，"谁改了什么"始终有
  单一责任链；M7-8 定稿后工程档合并的唯一路径是父的 `merge_worktree` 工具
  （`add -N` → `diff --binary` → 主工作区 `apply`，不用朴素拷贝 / `cherry-pick`）；
- **非 Git 仓库自动降级**为默认档并明确告知父智能体（不是静默）；
- **清理生命周期**：worktree 在父合并或放弃后清理；私有目录按会话保留策略；
  **异常中断后的孤儿 worktree 必须回收**（有专门用例）。

**M7-7 落地：默认档（2026-12-27）**

- **写收窄落在 `Boundary.write_root`**：默认档子智能体获得自己的
  `<根工作区>/.meteor/agents/<agent_id>/`（`0o700`，容器新建时同样收紧）；读范围仍是工作区；
  每个子智能体有自己的目录，兄弟 / 子孙互不覆盖。只读档子智能体不分配私有目录；
- **私有目录在工作区内，但不是宪法层**：宪法层（会话日志 / 快照 / 凭证）仍在工作区之外，
  `new_session()` 的工作区外硬校验不变；私有目录是边界内可写目录，靠 `write_root` 判定
  与沙箱策略约束（`tests/test_architecture_guard.py` 守判定器 / 沙箱真的读它）；
- **创建与残留处理**：`agent/private_dirs.py::prepare_private_dir` 在建句柄后创建目录；
  容器被符号链接 / 文件占用时拒绝（防止把写隔离目录指到工作区外）；同名残留目录
  （异常中断留下）在派生前清掉，避免混进本轮回传清单；
- **判定器**：写原语 / 写 grant 落在 `write_root` 外一律 **deny**（规则 allow 与人批准都救不回来，
  `danger-full-access` 下也按写收窄拒）；读工作区照旧 allow；
  **没有生效的第 2 级沙箱时写隔离下的 `bash` 退回逐条 ask**（降级不能放宽判定）；
- **沙箱策略**：`Boundary.write_root` 存在时 `workspace-write` 的可写根**只含私有目录**
  （加用户临时根；工作区在临时根内时不加临时根），`bash` 也写不了主工作区；
  `read-only` 仍为空；`bash` 的沙箱拒绝提示会说明"只能写私有目录"；
- **产物清单**：默认档的 `changes` 从私有目录**目录扫描**得出（相对工作区路径，如
  `.meteor/agents/<id>/out.txt`，不靠模型自报，按子树 id 汇总），嵌套委派的孙目录也计入；
  `bash` 写进私有目录的文件同样出现在清单里；
  **缓存 / 元数据目录不进清单**（`__pycache__` / `.pytest_cache` / `.mypy_cache` /
  `.ruff_cache` / `.git`——与工程档 `worktrees.EXCLUDED_DIRS` 同口径；默认档**不能**排除
  `.meteor`，私有目录本身就在里面）。这条是 M7-15 的实验撞出来的（子智能体在私有目录里
  `import` 自己写的模块会留下 `__pycache__`，原先会被算进 `changes`，父按清单合并会把缓存
  带回主工作区），**M7-16 收尾时补上**（`private_dirs.EXCLUDED_DIR_NAMES` + 两条回归用例，
  其中一条用元测试锁住"两档排除口径必须一致"）；
- **系统提示**：environment 段在存在 `write_root` 时额外写"可写目录：…"（告知模型实际边界，
  但边界本身由判定 + 沙箱执行，不靠提示）；
- **清理策略**：私有目录**按会话保留**（父需审查 / 合并产物）；`SessionStartup.close()`
  删除本会话登记的目录、清理 `.meteor/agents/` 内其余孤儿目录，并回收空的
  `.meteor/agents` / `.meteor`；`cleanup_private_dirs` 只删容器内路径（句柄列表被篡改
  也不能删到工作区别处），容器被符号链接占用时不跟随；
- **写前快照与撤销（D18）**：私有目录写入继续走根会话的 `SnapshotStore`，按实际路径记
  `SnapshotEvent` / `SideEffectEvent`，可被子智能体自己撤销；根撤销不动子、子撤销不动根。

**M7-7 局限**：第 1 级（无操作系统沙箱）下 `bash` 仍能写主工作区（逐条 ask 让人判断，但
`rm` 拦不住；横幅如实说明）；同一工作区并发跑多个会话时，会话关闭的孤儿回收可能清掉另一个
会话尚未合并的私有目录（文档建议不要在同一工作区并发跑多个会话）。

**M7-8 落地：工程档（git worktree，2026-12-27）**

- **创建**：`agent/worktrees.py::create_worktree` 用 `git worktree add -b meteor/<agent_id> <path> HEAD`
  创建 `.meteor/worktrees/<agent_id>/`；创建前检查：
  * 非 Git 仓库 / 零 commit（`HEAD` 不存在）→ `WorktreeUnavailable`，`spawn_inherited_child`
    **自动降级为默认档私有目录并记 `WorktreeEvent(action="degraded")`**，父智能体在
    delegate 回传结果（`[写隔离降级] ...`）与 `metadata.isolation_notice` / `degraded_from`
    里被明确告知（不是静默）；
  * 主工作区有未提交 / 未跟踪改动 → `WorktreeError`（D8），委派返回可读拒绝原因、
    不自动 stash、不建 worktree、不记 `AgentSpawnedEvent`；
  * 目标路径已有残留 → 先 `unlock` → `remove --force` → `prune` → `branch -D` 回收再创建
    （回收必须先于创建，W7）；容器 / 叶子路径是符号链接时拒绝；
  * `.meteor/` 未被忽略时写入本仓库 `.git/info/exclude`（不弄脏主工作区），
    否则 `git status` 会把 worktree 当未跟踪（W3）；不执行/不依赖 `git clean -ffdx`；
- **边界收窄**：工程档子智能体的 `Boundary.workspace` 与 `write_root` 都是该 worktree，
  `write_isolation == "git-worktree"`；`workspace` 必须在父边界之内（收窄器拒绝时清理 worktree
  并抛可读 `InheritanceError`）；只读父 / 只读子不创建 worktree；子智能体**不提交**
  （系统提示明示，`merge_worktree` 也不接受子提交——见下）；
- **改动清单**：工程档 `changes` 来自 `git add -N` + `git diff --no-renames --name-status HEAD`
  的摘要条目（`M a.txt` / `A c.txt` / `D b.txt`），**排除** `.pytest_cache` / `__pycache__` /
  `.mypy_cache` / `.ruff_cache` / `.meteor` / `.git`；嵌套子树里的工程档 worktree 与默认档
  私有目录一起汇总；
- **父显式合并**：新增 `merge_worktree(child_id, action=merge|discard)` 工具（`agent/worktree_tool.py`，
  由 `app/tool_wiring.py` 装配在 `delegate` 之后），只有**派生该子智能体的父智能体**能调用
  （`_spawner_for` 校验父子关系，越权返回可读错误）。合并唯一路径：
  `git add -N`（新文件进 diff，W9/W16）→ 只对清单内文件 `git diff --binary --no-renames HEAD`
  （二进制无损、整批原子，W10）→ 主工作区 `git apply --binary`；**冲突 / apply 失败不修改
  主工作区、保留 worktree**，返回可读原因；子智能体 commit 过则拒绝合并；成功后
  `worktree remove --force` → `prune` → `branch -D` 清理；合并 / 失败 / 放弃分别记
  `WorktreeEvent(action="merged"|"merge_failed"|"cleaned")`（可持久化事件，不投影进模型上下文）；
- **清理与孤儿回收**：`AgentHandle.worktrees` 登记根句柄；父取消 / 异常结束的子树回收
  （`discard_subtree` → `finish_child(discard_worktree=True)`）丢弃工程档 worktree；
  正常完成保留给父审查；`SessionStartup.close()` 调 `cleanup_worktrees` 清理登记项 +
  容器内孤儿 + 空容器；新建 / 恢复 / 分叉会话启动时调 `recover_orphan_worktrees` 做
  `unlock` → `prune` → `branch -D`（父崩溃 / 中断后的孤儿有专门用例）；容器或登记项被
  符号链接指向工作区外时不跟随，只报告错误；
- **系统提示**：工程档子智能体的 environment 段写明可写目录是 worktree、可改码自测、
  **不要 git commit**、父用 `merge_worktree` 显式合并；
- **快照 / spill 目录不进 worktree**：会话 `tmp/<session_id>` 与 `snapshots/<session_id>`
  在工作区之外，worktree 只基于 `HEAD` 检出；worktree 内的写入仍走根会话 `SnapshotStore`，
  记录实际路径（`.meteor/worktrees/<id>/...`），可被子智能体自己撤销；父合并只改主工作区
  文件、不动快照 / spill 目录；父合并冲突时以 `git apply` 原子失败，不碰会话状态目录；
- **测试**：`tests/test_m7_write_isolation_worktree.py`（68 个用例，真实 git 仓库：创建 / D8 /
  降级 / 冲突 / 二进制 / 子提交拒绝 / 并发 / 改动清单排除缓存 / 父显式合并与事件 / 会话关闭与
  孤儿回收 / 父异常结束丢弃 / 恢复分叉回归 / 守卫）。

**M7-8 回顾修复（2026-12-27，M7-5～M7-8 复查一轮）**

- **脏工作区检查排除 `.meteor/`**：`.meteor/` 是 harness 自己的目录（默认档私有目录 / worktree 容器），
  不是用户的未提交改动。此前仓库没把 `.meteor/` 放进忽略规则、且同一会话先派过默认档子智能体时，
  工程档会被 D8 以 `?? .meteor/` 误拒；用户自己的改动仍按 D8 拒绝；
- **工作区必须是仓库根目录**：`git worktree` 检出的是整个仓库——工作区只是仓库的子目录时，
  子智能体会通过检出内容读到工作区之外的文件（内容层面的边界放宽）。现在这种工作区按
  `WorktreeUnavailable` 自动降级为默认档并告知父智能体，不创建 worktree；
- **分支名预检**：子智能体名可能含 `:` / 空格 / `~` 等不能出现在 git 分支名里的字符，
  创建前用 `git check-ref-format --branch` 校验并给出可读原因（而不是 git 的原始报错）；
- **大改动集**：`git add -N` 经 stdin 传路径；补丁按 200 个文件一块 `git diff --binary` 后拼接——
  `git apply` 对拼接结果仍是整批原子应用（`git diff` 不支持 `--pathspec-from-file`）；
  检出 / 应用补丁的超时放宽到 300 秒；
- **派生后半段失败不留半成品**：模型视图 / 引擎派生失败时，子节点从树上摘掉、记
  `AgentFinishedEvent(error)`、丢弃工程档 worktree、撤销登记；`record_event=False` 时
  不再多记 `WorktreeEvent`；
- **只读档位不能合并**：`merge_worktree` 声明为 `read`（路径由 `child_id` 推导、不在参数里），
  但合并会改写主工作区——只读父智能体现在被显式拒绝，不靠声明绕过判定；
- **只读 + 工程档的请求直接拒绝**：`write_isolation="git-worktree"` 与 `mode="read-only"`
  不能同时申请（工程档需要写 worktree）。

**M7-8 局限**：工程档是完整检出（W15：每个子智能体一份磁盘与检出时间，大仓库成本线性增长，
不做复用 / 缓存）；主工作区脏时拒绝创建（用户需先提交或暂存）；合并冲突由父显式处理，
harness 不做语义合并；子智能体不能提交（要补丁而不是 commit，无法使用 `cherry-pick`）；
非 Git 仓库 / 零 commit 只能降级为默认档；同一工作区并发跑多个会话时孤儿回收可能清掉
另一个会话尚未合并的 worktree（文档建议不要在同一工作区并发跑多个会话）。

## 理由

- 两档兼顾了零成本调研与真实工程改码自测；
- "父是唯一写主工作区的角色"让责任链单一——合并是有意的摩擦，不是缺陷；
- 拒绝脏改动比自动 stash 诚实：stash 会动用户的工作区状态，
  而 harness 不该替用户决定；
- 孤儿回收必须落地：M5-8 的目录加固与 M6-13 的进程泄漏是同一类教训
  （"崩溃后留下什么"必须有用例）。

## 代价

- 父智能体要多一步合并（拷贝 / 应用 diff / cherry-pick），合并可能失败；
- worktree 依赖 Git；默认基于 `HEAD`，不含脏改动（要显式处理或要求先提交/暂存）；
- 两档都要维护清理策略（私有目录的会话保留策略 + worktree 的孤儿回收）；
- 工程档多一份完整副本（磁盘与创建时间）。

## 局限

- **默认档共享工作区读视图**：子智能体可能读到父智能体正在修改的中间状态；
- **合并冲突**由父智能体显式处理，harness 不做语义合并；
- **TMerge 式的验证重放**留待后续（多分支并行改同一文件的语义合并成为瓶颈时再考虑）；
- 非 Git 仓库拿不到工程档——降级必须**告知**，否则父智能体会以为子智能体验证过了。
- **子智能体在 worktree 里不能提交**（写主仓库 `.git` 需要额外放行——W8）——
  合并由父用 `add -N` + `diff --binary` + `apply` 完成，不是 cherry-pick；
- **worktree 是完整检出**（W15）：大仓库上每个子智能体都要付一份磁盘与检出时间；
- **工程档子智能体只能再派只读的孙智能体**：它的边界是它的 worktree，默认档孙子的私有目录
  （根工作区 `.meteor/agents/<id>/`）落在它之外，收窄器拒绝；要嵌套改码请由上层分别委派；
- **合并后撤销子的写入不等于撤销合并**：子智能体在 worktree 里的写入按 worktree 实际路径记
  写前快照、可被子自己撤销；父合并并清理 worktree 之后，子再撤销只会把文件还原到一个已被
  回收的目录（会话关闭时清掉），**不会**回滚已落到主工作区的改动——回滚合并是父对自己
  工作区改动的显式撤销；
- **孤儿 worktree 没有宽限期**：总计划把"worktree 宽限期"列为待拍板的数字，实现里
  会话启动时的孤儿回收是**立即**执行的（没有宽限期）。父进程崩溃后尚未合并的 worktree
  会在下次会话启动时被回收——这是有意的取舍（无主的 `meteor/*` 分支与未审查的改动不可信），
  代价是崩溃场景下未合并的工作会丢；要保留就在父还在时显式 `merge_worktree`。

## 推翻条件

- 多分支并行修改同一文件的语义合并成为瓶颈 → 重新评估 TMerge 式重放；
- 真实任务里工程档的创建 / 合并开销明显大于收益 → 把工程档降为条件步骤，
  只保留默认档（并如实写进局限）；
- 出现"子智能体必须直接写主工作区"的真实需求 → 那说明写隔离模型缺了一档，
  应该加**显式授权**而不是放开隔离。


## 结项后复审修正（2026-12-30）

- **写原语的 TOCTOU 已堵住**（审查里唯一的 P0）：判定器检查的是解析后的真实路径，而 `write_file` /
  `edit_file` 此前往下写时要经过目录链——判定时是真实目录、写入时换成符号链接，`mkdir` / `mkstemp`
  会跟着链接写到 `write_root` 与宪法层之外，第 2 级沙箱拦不住（写原语跑在 harness 进程里）。
  现在逐级用 `O_NOFOLLOW` 打开目录、在 `dir_fd` 上创建 / 替换；目录链被替换就拒绝（`PathSwappedError`）。
  这是写原语的性质，对所有档位生效，不限于写隔离。
- **Git 元数据不可写**：工作区里任何一级 `.git` 都拒绝写（含工程档 worktree 的 `.git` 指针文件）；
  合并前还会核对 worktree 的 `.git` 仍指向主仓库为它登记的位置——此前把指针改写成主仓库的 `.git`，
  harness 的 `git add -N` 就会把意图添加写进主仓库索引。第 1 级下的 `bash` 仍能改它（黑盒），这是已知局限。
- **合并可以撤销**：`merge_worktree` 先给每个将被改动的文件拍写前快照，合并成功后记成
  `SnapshotEvent` + 可撤销的 `SideEffectEvent`——此前"父可以撤销这次合并"只是一句话。
- **合并的保真**：git 调用统一关闭 `core.quotePath` 并按 NUL 分隔读改动清单，非 ASCII 文件名真的会落地
  （此前"报成功但没落地"，然后 worktree 被清理）；被 `.gitignore` 规则忽略的新文件在委派结果里如实列出。
- **脏检查不受用户配置影响**：`status.showUntrackedFiles=no` 不能让未跟踪文件从 D8 的检查里消失。
- **找不到 git 按降级处理**（`WorktreeUnavailable`），不再报"不是 Git 仓库"或无法解决的错误。
- **容器权限**：已存在的 `.meteor` / `.meteor/agents` / `.meteor/worktrees` 也会收紧到 `0o700`；
  私有目录改动清单只列普通文件（FIFO / 套接字不进清单）。
- **同名不同 id**：私有目录与 worktree 都拒绝"折叠后同名、实际名字不同"的目录（`Writer` vs `writer`），
  不再当成残留清掉。

回归用例：`tests/test_m7_deep_review.py`。

## 相关

- [原理 09 · 多智能体](../../10-concepts/09-multi-agent.md)
- [ADR-0004 · 多智能体一等公民](0004-multi-agent-first-class.md)（并发与写目录）
- [ADR-0006 · 边界内完全信任](0006-trust-boundary.md)
- [ADR-0018 · 权限判定与审批接缝](0018-permission-and-approval.md)
- [能力边界](../boundary.md)
