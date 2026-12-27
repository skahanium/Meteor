# M7-7 · 写隔离·默认档：私有目录

> 生命周期：M7 阶段结束时删除。结论回写 `docs/20-design/decisions/0024-write-isolation.md`、`docs/20-design/boundary.md`（子智能体的写目录）、`docs/30-guide/debugging.md`。

> **状态：** 完成

> **落地：**
> - `src/meteor/types.py`：`Boundary` 新增 `write_root: Path | None = None`（写收窄；
>   根智能体为 `None`，默认档子智能体为 `<工作区>/.meteor/agents/<agent_id>/`）；
> - `src/meteor/agent/private_dirs.py`（新建）：`private_dir_for` / `prepare_private_dir`（创建并收紧 `0o700`、
>   清理同名残留、拒绝对符号链接容器跟随）/ `register_private_dir` / `cleanup_private_dirs`
>   （会话关闭清理 + 容器内孤儿回收 + 空容器回收）/ `scan_private_dir` / `collect_private_changes`；
> - `src/meteor/agent/inheritance.py`：`spawn_inherited_child` 按默认档写隔离给每个子智能体分配
>   自己的私有写目录（写进 `Boundary.write_root`，过 M7-4 收窄器），创建并登记到根句柄；
>   只读档子智能体不创建私有目录；
> - `src/meteor/agent/handle.py`：`AgentHandle.private_dirs`（根句柄登记本会话创建的私有目录）；
> - `src/meteor/permission/engine.py`：写收窄判定——写原语/写 grant 落在 `write_root` 外
>   **deny**（宪法层语义，规则 allow 与人批准都救不回来）；`read` 工作区照旧；
>   无第 2 级沙箱时写隔离下的 `bash` 退回逐条 ask（降级不能放宽判定）；
> - `src/meteor/permission/boundary.py`：`narrow_boundary` 支持 `write_root`——丢掉写收窄、
>   写整个工作区、换到容器外都 `BoundaryWidenError`；兄弟私有目录允许；
> - `src/meteor/sandbox/policy.py`：`Boundary.write_root` 存在时 `workspace-write` 的可写根
>   **只含私有目录**（加用户临时根，工作区在临时根里时不加临时根）；`read-only` 仍为空；
> - `src/meteor/tools/bash.py`：沙箱拒绝提示区分写隔离档（说明只能写私有目录，不是让模型申请授权）；
> - `src/meteor/agent/delegate.py`：默认子规格改为写隔离档（父是 read-only 时仍只读）；
>   `changes` 对私有目录档从目录扫描得出（`collect_private_changes`，按子树 id 汇总），
>   失败路径同样带扫描清单；`DELEGATE_DESCRIPTION` / `DELEGATE_SCHEMA` 更新；
> - `src/meteor/context/assembler.py`：有 `write_root` 时 environment 段额外写"可写目录：…"；
> - `src/meteor/app/session_wiring.py`：`SessionStartup.close()` 增加 `cleanup_private_dirs`；
> - `tests/test_m7_write_isolation_private.py`（新建，47 个用例，8 个测试类）；更新
>   `tests/test_m7_delegate.py` 两格（改动清单与默认边界）与 `tests/test_architecture_guard.py`
>   一条新守卫（守卫 30 条）。

> **新增测试数与文件：** 47 个用例 / 1 个文件；零回归：**2325 passed / 3 skipped**
> （2277 + 47 + 1 条新守卫）；`basedpyright` 0/0；守卫 **30 条**全过；`loop.py` 仍 **289 行**（未动）。

> **与施工单不同需要说明的地方：**
> 1. **默认子边界从"只读"改为"写隔离档"**：M7-5 的 `delegate` 默认是只读；M7-7 按 ADR-0004 的
>    默认档改为"读工作区、只写 `.meteor/agents/<agent_id>/`"（父为 read-only 时子保持只读）。
>    已同步更新 `test_m7_delegate.py` 的默认边界与改动清单两格；
> 2. **写收窄落在 `Boundary.write_root`**（而不是新开一层权限概念）：判定器与沙箱策略都读它，
>    收窄器把它当宽窄维度校验；`Boundary.write_isolation` 仍是档位名（默认档 / 工程档）；
> 3. **`changes` 口径**：私有目录档从目录扫描得出（相对工作区路径，如 `.meteor/agents/<id>/out.txt`），
>    与 `SideEffectEvent` 无关（bash 写私有目录也会出现在清单里）；非 `private-dir` 档沿用事件汇总；
> 4. **写前快照（D18）**：子句柄继续共用根会话的 `SnapshotStore(info.snapshot_dir)`，
>    私有目录写入按实际路径记 `SnapshotEvent` / `SideEffectEvent`，因此可被子智能体自己撤销；
>    根撤销不动子文件、子撤销不动根文件；
> 5. **清理策略**：会话内保留私有目录（父需审查 / 合并产物）；`SessionStartup.close()` 删除本会话
>    登记的目录并清理 `/.meteor/agents/` 内的孤儿目录、回收空容器；异常中断来不及跑关闭清理时，
>    下次同名子智能体派生会先清掉同名目录（避免上一轮残留混进回传清单）；
> 6. **无第 2 级沙箱时的 `bash`**：写隔离下 `bash` 是黑盒，判定退回逐条 ask（降级不能放宽判定）；
>    第 2 级生效时由 Seatbelt 强制只写私有目录。
>
> **局限：**
> - 第 1 级（无操作系统沙箱）下 `bash` 仍能写主工作区——逐条 ask 让人判断，但 `rm` 之类拦不住
>   （与只读档位下 `bash` 的局限同类，横幅会如实说明）；
> - 默认档共享工作区读视图：子智能体可能读到父智能体正在修改的中间状态（ADR-0004 已知局限）；
> - `.meteor/agents/<id>/` 在 `pytest` 的临时目录里会落在可写临时根内（`policy_for` 对
>   "工作区在临时根内"的情况已不额外放行临时根，但用户自选的临时根语义仍是 `USER_TEMP_ROOT`）；
> - 同一工作区并发跑多个会话时，会话关闭的孤儿回收可能清掉另一个会话尚未合并的私有目录
>   （文档建议不要在同一工作区并发跑多个会话）。

## 〇、回顾修复（2026-12-27，M7-5～M7-8 复查一轮）

`spawn_inherited_child` 的后半段（私有目录 / 模型视图 / 引擎派生）失败时，此前会把子句柄留在树上；
现在统一摘掉子节点、记 `AgentFinishedEvent(error)`、撤销私有目录登记（与 M7-8 的 worktree 回收同一条路）。
回归用例在 `tests/test_m7_write_isolation_worktree.py::TestInheritedWorktree::test_post_spawn_failure_reaps_child_and_discards_worktree`。

## 一、目标

ADR-0004 的两档写隔离先落**默认档**：子智能体**读工作区、只写 `.meteor/agents/<agent_id>/`**，
不能独立跑测试验证（只产材料，不改源码）。

配套规则里本步要落的两条：**父智能体仍是唯一能写主工作区的角色**；
子智能体的回传包含**改动清单**（私有目录档为相对路径清单）。

## 二、依赖

M7-5（委派与回传）。**不依赖**探路（工程档才需要）。

## 三、交付物

- `.meteor/agents/<agent_id>/` 的创建与权限；
- 子智能体边界的**写收窄**（只写私有目录、读工作区照旧）——接 M7-4 的收窄器；
- 产物清单（相对路径列表）进回传；
- 清理策略（按会话保留策略；异常中断后的残留处理）；
- **写前快照与子智能体的写**（现状：快照存储在**根会话**的 `snapshots/<id>/`，
  `app/session_wiring.py:299`）——子智能体在私有目录里的写是否可撤销、快照路径怎么记，
  要在这里定（与 M7-4 的撤销作用域是同一件事，D18）；
- 测试：`tests/test_m7_write_isolation_private.py`。

## 四、验收标准

- 子智能体**写不了**主工作区（有反向验证：父智能体同样的写操作可以）；
- 子智能体**读得到**工作区（边界内零打扰）；
- 回传的改动清单与私有目录里的实际文件**逐条对得上**；
- 父智能体合并产物后主工作区才有改动（"谁改了什么"单一责任链）；
- 清理策略有断言（会话关闭后目录状态符合约定）；
- 真实 `run_agent` 端到端 + 恢复 / 分叉回归；2109 零回归；`basedpyright` 0/0。

- **通用六项全绿**：真实 `run_agent` 端到端、恢复 / 分叉回归、`basedpyright` 0 error / 0 warning、
  `loop.py` ≤ 300（且 `< 291`）、架构守卫全过（条数同步 `development.md`，有元测试守）、2109 基线零回归。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 私有目录在工作区内 | 与"宪法层必须在工作区外"不冲突（它不是宪法层），但要写清并有守卫断言 |
| 读到父的中间状态 | ADR-0004 已知局限，如实写进局限（默认档共享读视图） |
| 产物清单漏文件 | 清单从目录扫描得出，不靠模型自报 |
| 清理时机不清 | 明确"按会话保留策略"，异常中断的残留由收尾的孤儿回收统一处理 |
