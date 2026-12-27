# M7-1 探路结论：worktree 写隔离与 Textual 事件泵

> 生命周期：M7 阶段结束时删除。**结论回写** `docs/20-design/decisions/0024-write-isolation.md`、
> `docs/20-design/decisions/0025-tui-frontend.md`（把探路结论写成决定），并收缩 M7-8 / M7-10 范围。

> **状态：** 探路步，**未写 `src/` 与 `tests/`**。两个脚本可复跑：
> `notes/m7/spike_worktree.py`（16 条用例）与 `notes/m7/spike_tui.py`（10 条用例）。
> 环境：macOS arm64 · git 2.56.1 · Python 3.15.3 · textual 8.2.8 · rich 15.0.0。
> 实测日期 2026-12-26。

## 一、结论先行（写给 M7-8 与 M7-10 的施工者）

### git worktree（M7-8）

**能做，但有 4 条硬限制、10 条坑。** 探路判定：**工程档保留，按下面的路走**。

必须守的规则（每条都有实测）：

1. **`worktree add` 必须带 `-b <唯一分支名>`**——不给 commit-ish 会按路径 basename 自动建分支
   （不可控）；给 `HEAD` 会检出**游离头**（detached）；同名分支第二次 `-b` 报
   `a branch named 'child-1' already exists`，而 `worktree add <path> child-1` 检出已有分支报
   `already used by worktree`（W1 / W2）。→ **每个子智能体用宽一层的唯一分支名**（如 `meteor/<agent_id>`）。
2. **worktree 放在主工作区之外**——放 `.meteor/worktrees/<id>` 里 `git status` 会把它当未跟踪（`?? .meteor/`），
   `git clean -fdx` **跳过**嵌套仓库（靠的是 `-ff` 才删得掉），普通子目录则**直接删掉**（W3）。
   两个结论都成立：放进 `.gitignore`，并且**禁止在主工作区跑 `git clean -ffdx`**。
3. **主工作区脏改动必须拒绝创建**（D8 实测坐实）：子 worktree 只看得到 `HEAD`，
   看不到父的未提交改动、未跟踪文件、被忽略文件（依赖目录 / 构建产物 / `.env` 全不在里面，
   自跑测试可能因为缺依赖而失败）（W4）。**空仓库（零 commit）与零跟踪文件**也会失败（W5）。
4. **合并用「`git add -N` + `git diff --binary HEAD` + `git apply`」**，不要用朴素拷贝与 cherry-pick：
   - 朴素拷贝会静默覆盖父的并发改动、复活被删的文件、把 `.pytest_cache` 带进主工作区（W9）；
   - 按清单（`git diff --name-status` + `git ls-files --others`）拷贝是可以的，但**必须自己检测冲突**
     ——不检测就会静默覆盖（W9 ②）；冲突检测后父的文件保持原样、冲突被报出（W9 ③）；
   - `git diff` 默认**丢二进制内容**（W10：不带 `--binary` 的补丁在干净主工作区上**整批原子失败**）；
   - cherry-pick 在两边改了同一处时留下 `UU` 状态，要 `--abort` 才会恢复（W11）；
   - **新文件默认不进 `git diff`**——先 `git add -N` 全部未跟踪文件，之后 `git diff --binary HEAD`
     就包含修改 / 删除 / 新增（W16 实测通过）。
   → **合并 = `git add -N` → `git diff --binary HEAD` → `git apply`（在主工作区）**。
   `git apply` 是**原子**的：一条失败整批不落地（W10），天然满足"合并可失败"。
   冲突检测不依赖它——`apply` 自己会失败（W10 脏工作区 `--check` 退出码 1）。
5. **回收是三步**：`worktree unlock`（`--lock` 过的先解锁）→ `worktree prune`（清 `.git/worktrees/<name>` 元数据）
   → `git branch -D <分支>`（prune 后**分支仍在**，且**元数据还在时删分支会失败**——W12 实测顺序敏感）。
   `worktree remove` 对脏 worktree 失败，要 `--force`（W13）。
6. **目标目录已存在且非空 → `worktree add` 失败**（W7）——回收孤儿必须**先于**创建，否则子智能体起不来。

**"做不到"的 4 条（都是实测，不是推断）**：

- 同一个分支不能被两个 worktree 同时检出（W2）；
- 零 commit 仓库不能建 worktree（W5）；
- 非 git 目录不能建 worktree（W6）——**必须降级且告知**；
- 目标路径已存在不能建 worktree（W7）。

**成本**：500 文件（各 2 KB）仓库 `worktree add` 74 ms、worktree 约 1000 KB（完整检出）——
**磁盘与检出时间随仓库线性增长，每个子智能体都要付一份**（W15）。大仓库上要有上限 / 回收策略。

**并发是安全的**：两个 `worktree add`、两个 worktree 并发 `commit` 全部成功（W14）——
共用主仓库对象库没问题，每个 worktree 有自己独立的 index。

### Textual 事件泵（M7-10）

**能做，10 条用例里 6 条可行、4 条有坑、0 条不可行。** 判定：**TUI 按计划上，不降级**。

必须守的规则（每条都有实测）：

1. **事件泵 = `EventStream.add_listener` → 攒批 → `app.post_message(EventBatch)`**
   → `on_event_batch`。同 loop 下 1000 条事件两条路都送达，但**逐条 post 比攒批慢 8.4×**（W/U2）——
   流式增量必须攒批（按 16 条 / 或按帧）。`post_message` 是 Textual 声明线程安全的入口，
   跨线程 emit 实测能送到 UI（U7）。
   **不要用 `EventStream.subscribe()` 的 `asyncio.Queue` 做事件泵**：它只在事件循环线程里被安全唤醒；
   跨线程实测虽然也送达了，但没有文档保证——探路**没有**证明它安全，只证明了本机"暂时没坏"。
2. **`ctrl+c` 的默认绑定是 `help_quit`（只提示怎么退出），不是退出**；`ctrl+q` 才是退出（U0 / U8）。
   两态 Ctrl-C 必须**自己覆盖 `Binding('ctrl+c', 'cancel_turn', priority=True)`**；
   不覆盖按 ctrl+c 什么都不发生（U8 实测：`is_running` 前后都是 True）。
3. **`pilot.pause()` 不是确定性同步**——它走 `wait_for_idle`，按 `process_time()` 与墙钟比对判空闲，
   是时间启发式（U0 读源码）。**TUI 测试必须自带确定性的同步原语**：
   计数 + `asyncio.Event`（`SpikeApp.wait_handled(n)` 是原型）或等一个消息处理完再断言
   （U3 第一版就踩了：队列一变就读 widget 内容，读到旧的）。
4. **无 TTY 时 `App().run()` 不报错也不降级**——退出码 0、把终端控制序列吐到 stderr（U9）。
   **CLI 入口必须自己检查 `sys.stdin.isatty()`**，无 TTY 走 `-p` / `--json` 并给可读错误。
5. **队列式审批器必须做三件事**（原型 `QueueApprover`，U4–U6 全过）：
   - **FIFO 排队**：并发两条 `ask` 时队头先答，第二条仍在等（U4）——队列天然串行，
     **不需要依赖 `loop.py` 每批工具一把的那把锁**；
   - **等待者被取消时从队列摘掉**（U5：`task.cancel()` → 队列残留 0 条）；
   - **退出时必须 `deny_all()`**——否则等待中的 `ask` 永远挂着（U6）。
   `ask` 等着的时候事件泵照常工作（U3：等待期间又送来 3 条事件，全部处理）。
6. **TUI 读取 widget 内容用 `Static.content`**（textual 8.x 没有 `.renderable`）——
   第一版探路脚本踩了 `AttributeError`（U3）。

## 二、逐条结论（16 + 10）

### worktree（`spike_worktree.py`）

| # | 用例 | 判定 | 关键测量 |
|---|---|---|---|
| W1 | `worktree add` 三种写法 | 有坑 | 不给 commit-ish → 分支名=basename；给 `HEAD` → 游离头；给 `-b <名>` → 可控 |
| W2 | 分支名冲突 / 重复检出 | 不可行 | `-b child-1`（已存在）退出码 255；检出已有分支退出码 128 |
| W3 | worktree 放在工作区之内 | 有坑 | `git status` 显示 `?? .meteor/`；`clean -fdx` 跳过嵌套仓库、`clean -ffdx` 删掉；普通子目录被 `clean -fdx` 直接删 |
| W4 | 主工作区脏 / 未跟踪 / 被忽略 | 有坑 | 子 worktree 里 a.txt=HEAD 版本；未跟踪、被忽略文件都不在 |
| W5 | 零 commit 仓库 | 不可行 | `invalid reference: HEAD`（退出码 128） |
| W6 | 非 git 目录 | 不可行 | `not a git repository`（退出码 128） |
| W7 | 目标路径已存在 | 不可行 | `already exists`（退出码 128） |
| W8 | worktree 里跑 git 写操作写主仓库 `.git` | 有坑 | 主仓库 `.git` 只读后 add/commit 失败（`Permission denied` 写 `index.lock`）；`status` 写 1 处、`add` 4 处、`commit` 7 处；`.git` 是文件（gitdir 指针） |
| W9 | 合并 A·拷贝产物 | 有坑 | 朴素拷贝静默覆盖 + 复活删除 + 带缓存；清单拷贝漏新文件（`c.txt` 没搬）；清单+冲突检测保住父版本并报冲突 |
| W10 | 合并 B·diff + apply | 有坑 | 不带 `--binary` 丢二进制且**整批原子失败**；带 `--binary` 成功；脏工作区 `--check` 退出码 1 |
| W11 | 合并 C·cherry-pick | 有坑 | 干净成功；冲突留 `UU a.txt`；`--abort` 恢复 |
| W12 | 孤儿回收 | 有坑 | `unlock` 后才 prune 掉 `--lock` 的；**元数据还在时删分支失败**；prune 不删分支 |
| W13 | remove 脏 worktree | 有坑 | 不改 `--force` 退出码 128 |
| W14 | 并发建 / 并发提交 | 可行 | 全部退出码 0 |
| W15 | 工程档成本 | 有坑 | 500×2KB：74 ms / 约 1000 KB |
| W16 | `git add -N` 让新文件进 diff | 可行 | `add -N` 后 diff 含新文件，`apply` 全部落地（含删除与二进制） |

### Textual（`spike_tui.py`）

| # | 用例 | 判定 | 关键测量 |
|---|---|---|---|
| U0 | 环境与默认绑定 | 有坑 | textual 8.2.8 / rich 15.0.0；默认绑定 `ctrl+q`→`quit`、`ctrl+c`→`help_quit`；`wait_for_idle` 用 `process_time()` |
| U1 | 事件泵（同 loop） | 可行 | 5 条按序送达 |
| U2 | 事件风暴（1000 条） | 有坑 | 逐条 14.0 ms vs 攒批 1.7 ms（8.4×） |
| U3 | 非阻塞审批 | 可行 | 等待期间事件泵照常；按 y 前/后队列正确 |
| U4 | 并发 ask 的 FIFO | 可行 | 队头先答，第二条仍等 |
| U5 | 取消等待者 | 可行 | `task.cancel()` → 队列残留 0 |
| U6 | 关闭时 pending | 可行 | `deny_all()` → 等待者拿到拒绝 |
| U7 | 跨线程 emit | 可行 | `post_message` 与 `subscribe()` 队列都送达（未证实会丢） |
| U8 | ctrl+c 默认绑定 | 有坑 | 未覆盖时不退出；覆盖后触发我们的 action |
| U9 | 无 TTY 降级 | 有坑 | 退出码 0、stderr 一串控制序列；`headless=True` 干净退出 |

## 三、否定性发现（M6-1 的纪律：至少三条）

1. **原以为“拷贝产物”是最简单的合并——其实它最危险**：不检测冲突就会静默覆盖父的并发改动，
   还会复活被删文件、把缓存目录带进主工作区（W9）。`git apply` 才是原子且会失败的那条路。
2. **原以为 `git clean -fdx` 会把嵌套 worktree 一起删掉——实测它跳过嵌套仓库**（W3），
   普通子目录才会被删掉，而 `-ff` 才会连 worktree 一起删。所以“放 `.gitignore` 里就安全”不成立，
   要同时禁掉 `clean -ffdx`。
3. **原以为跨线程的 `EventStream.subscribe()` 队列会丢事件——实测没丢**（U7）。
   结论改成：没有文档保证它安全，而 `post_message` 才是文档声明线程安全的入口——
   选它是**纪律**，不是“另一条路坏了”。
4. **原以为 `git diff` 含新文件——实测不含**（W9 ② 漏掉 `c.txt`），必须 `git add -N`（W16）。
5. **原以为 `worktree add HEAD` 是“从 HEAD 检出一个分支”——实测是游离头**（W1）。
6. **原以为 `pilot.pause()` 是等消息处理完——实测是 CPU 时间启发式**（U0 源码），
   而且第一次在 U3 里用它读到陈旧 widget 内容。
7. **原以为 `ctrl+c` 默认退出——实测绑定的是 `help_quit`**（U0 / U8）。

## 四、收缩后的范围（写回 step-08 / step-10）

### M7-8 写隔离·工程档——保留，范围收紧

**要做**（按实测定下的路）：

- `worktree add -b meteor/<agent_id> <path> HEAD`；路径在 `.meteor/worktrees/<id>/`（进 `.gitignore`）；
- 创建前检查：主工作区脏改动（D8）→ 拒绝并告知；零 commit / 非 git → 降级默认档并告知；
  目标目录已存在 → 先回收（unlock → prune → branch -D）；
- 合并：`git add -N` → `git diff --binary HEAD` → 主工作区 `git apply`；apply 失败 = 冲突，
  **不静默覆盖**，把失败原因原样告诉父智能体；合并成功后才 `worktree remove`；
- 回收：unlock → prune → branch -D，**会话关闭与异常路径都跑**；
- 子智能体边界的可写根 = worktree 目录；**`.git`（主仓库）只读**——
  子智能体在 worktree 里跑 `git add`/`commit` 需要写主仓库 `.git`（W8 实测），
  所以要么把 worktree 里的 git 写操作也放行（需把主仓库 `.git/worktrees/<name>` 与 objects 加进可写根），
  要么**不让子智能体提交**、只让它改文件、由父用 `add -N` + `diff` 合并。
  → **决定：子智能体不提交**（不改 `.git`），合并走 diff+apply。这条写进 step-08。

**不做**（探路砍掉 / 推迟）：

- 不要用 `cherry-pick` 作默认合并（要子智能体先 commit，就会去写主仓库 `.git`）；
- 不要用朴素拷贝（W9）；
- 不做 TMerge 式重放（ADR-0004 已列 M7 之后）；
- 不做自动 stash（D8 已定）；
- 不处理大仓库的检出成本（W15 只记数，不做缓存/工作区复用——记进局限）。

### M7-10 TUI 骨架——保留，范围收紧

**要做**（按实测定下的路）：

- 事件泵 = `add_listener` → **攒批** → `post_message`（不订阅 `subscribe()` 队列）；
- `Binding("ctrl+c", "cancel_turn", priority=True)` 自己覆盖；退出绑定保留 `ctrl+q`；
  会话退出前调 `approver.deny_all()`；
- CLI 入口 `sys.stdin.isatty()` 检查，无 TTY 走 `-p` / `--json`；
- TUI 测试的同步原语 = 计数 + `asyncio.Event`（**不用 `pilot.pause()` 当同步**）；
- `textual>=8.2` 进 `pyproject.toml`（实测 8.2.8，要求 `rich>=14.2`，项目 15.0.0 兼容）。

**不做**：

- 不做 `subscribe()` 的异步队列泵；
- 不依赖 `pilot.pause()` 的 idle 判断做断言；

## 五、失败路径与退路（预先说好，不临场决定）

- worktree 探路**可行**（4 条限制全部有绕法）→ **M7-8 按原计划做**，无降级；
- Textual 探路**可行**（0 条不可行）→ **M7-10 按原计划做**，无降级；
- 两个"不可行"都留了退路（W2/W5/W6/W7 都是**输入合法性检查**，不是能力缺失）：
  创建前检查 → 要么给出可读原因、要么降级默认档并告知——**不是**静默失败。

## 六、探路脚本的复跑方式

```bash
# worktree（不需要装新依赖）
pdm run python notes/m7/spike_worktree.py

# TUI（临时 venv：不往项目依赖里加 textual）
python3 -m venv /tmp/meteor-spike-tui-venv
/tmp/meteor-spike-tui-venv/bin/pip install textual httpx
PYTHONPATH=src /tmp/meteor-spike-tui-venv/bin/python notes/m7/spike_tui.py
```

两个脚本都**可复跑、不依赖外网、不留副作用**：
worktree 脚本只在 `tempfile.mkdtemp()` 里操作并在 `finally` 里整棵删掉，结束时自检
`git worktree list` 无残留（输出 `当前仓库里的探路残留：0 条`）；
TUI 脚本用 `run_test()` 的 headless 模式，不写文件。
