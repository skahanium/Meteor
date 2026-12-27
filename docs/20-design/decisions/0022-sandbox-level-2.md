# ADR-0022：第 2 级沙箱——`SandboxProvider`、Seatbelt 与降级

> 状态：已定稿（M6-13 收尾定稿）
> 日期：2026-12-26
> **M6-1 探路已出结论：Seatbelt 在本机可以作为第 2 级**——五条越界用例全部"做不到"，
> 每条都有无沙箱反向验证。下面「推翻条件」的第一条**没有触发**。
> M6-3 已实装 profile 生成与 `bash` 接线，M6-4 已落地逃逸矩阵，
> M6-5 已兑现「`read-only` 语义变更」（判定器 `readonly_enforced`）。

## 背景

M3 落地了第 1 级（收窄）与进程内判定，并诚实写明局限：**传了 `HOME`，
`bash` 子进程就能读 `~/.ssh`**——这不是实现疏漏，是"收窄"这一级的定义边界。
M5 收尾时这条局限被列为**高危遗留**：`bash` 没有路径声明时对宪法层是黑盒，
`cat` / `rm` 会话目录与快照目录拦不住；对 `bash` 的硬约束要靠 M6 的操作系统沙箱。

ADR-0007 早已定稿方向：**统一 `SandboxProvider` 接口，先在主开发平台
（macOS Seatbelt）做完整实现与逃逸测试**，Linux（Landlock / bubblewrap）与
Windows（受限令牌 + ACL）留作后续，未实现平台自动降级到第 1 级并明确告知。

本 ADR 记的是 M6 落地时的具体决定。

## 考虑过的方案

1. **给 `bash` 加路径解析**（从命令文本里猜要碰哪些文件）。
   问题：`base64 ~/.ssh/id_rsa` 拦不住；ADR-0016 已诚实界定这条做不到。
2. **三平台同时做**。问题：单人学习项目，重型平台系统编程会卡住 agent 主线
   （ADR-0007 已否决）。
3. **统一接口 + 主平台完整实现 + 其余平台显式降级**（ADR-0007 的路线，本 ADR 落实）。

## 决定

选方案 3。

- **接口**：`SandboxProvider` 协议（`name` / `level` / `available()` /
  `wrap(argv, *, policy)` / `describe()`）；`SandboxPolicy` 是纯数据，放在 `types.py`——
  与 `Boundary` / `SandboxMode` 同族，且 `tools` / `agent` / `app` 三层都要读它，
  放 `types.py` 就不必让这三层都依赖 `sandbox/`。
  **两个实现**：`NullSandboxProvider`（第 1 级，降级路径的正式实现）与
  `SeatbeltProvider`（第 2 级）。
- **规则来源**：**由判定结论 + `Boundary`** 生成，工具不自报。
  守住 `boundary.md` 的分工——判定管"这次操作该不该做"，沙箱管"这个进程实际上能碰什么"。
  策略生成**不做第二次路径解析**（M3 修过的 TOCTOU）：被判定的值（`granted` / `resolved_paths`）
  原样传下去，只对**根**（工作区、边界内额外根、宪法层目标）做 `normalize()`。
  `ask` 获批时用**实际批准的子集**，不用判定请求的全集——放行全集等于没批准。
- **可写范围**：工作区 + `PermissionEngine.extra_roots`（含 `<state_dir>/tmp/<session_id>/`
  的 spill 目录；**取判定器那一份**，判定与沙箱不各算各的）+ **`/private/var/folders`**
  （M6-1 实测：不放行它，`python3` / `git` 会往 stderr 打 `confstr()` 警告污染工具输出；
  `os.confstr("CS_DARWIN_USER_TEMP_DIR")` 在本机 Python 里不可用，拿不到更精确的那一层）。
  `read-only` 档位下可写根为空——"只读"由操作系统强制。
- **拒绝范围（宪法层）**：会话日志目录、快照目录、权限规则文件、凭证族
  （`~/.ssh` / `~/.aws` / `~/.gnupg` / `~/.netrc`）、harness 配置。
  路径比较**复用 `permission/paths.py` 的同一套归一化**（macOS 上 `casefold` + Unicode NFC）——
  M5 刚修过"大小写变体绕过宪法层"的高危缺陷，沙箱层不能重新漏出去。
  M6-4 实测：大小写变体与 NFC/NFD 变体都被拦住。
- **网络**：默认拒绝；`Boundary.allowed_hosts` 与本次获批的 `grant_hosts` 例外。
- **授权联动**：`grant_paths` / `grant_hosts` 获批后进入**本次子进程**的策略，
  **不写进持久配置、不扩大永久规则**（与 `pipeline.py` 现有做法一致）。M6-3 已落地。
- **降级语义**：能力探测失败（非 macOS / 无 `sandbox-exec` / 自检失败 / 探测抛异常）
  → 退回第 1 级 + 横幅明示当前级别与原因 + 记 `SandboxDegradedEvent`；
  **降级不是错误**，会话照常进行；**降级绝不放宽判定**。
- **`read-only` 语义变更**（**已在 M6-5 兑现**）：
  沙箱能真正强制只读后，`read-only` 下的 `bash` 从 ask 回到 allow
  （兑现 `ADR-0018:64` 的推翻条件）；**仅当沙箱可用**——降级时保持 ask。
- **逃逸测试要求**：越界读 / 写 / 网络 / 宪法层目录 / 符号链接 / `..` /
  大小写变体 / Unicode 变体 / 进程派生 / `danger-full-access` 每格一个独立用例，
  **跑在真实 `sandbox-exec` 上**；每格先做"无沙箱下本来会成功"的反向验证；
  降级路径用例**永不 skip**。M6-4 已落地 32 格。

## 理由

- 规则来自判定结论而不是工具自报，避免"模型自报边界"；
- `SandboxPolicy` 放 `types.py`，让 `tools` / `agent` / `app` 读它时不必依赖 `sandbox/`；
- 沙箱与收窄**是两层，不是一层**：收窄管"没给的东西"，沙箱管"给了的也不许越界用"，
  落地沙箱**不删收窄**；
- 降级必须显式告知——ADR-0007 点名的失败模式正是"以为有沙箱其实没有"。

## 代价

- profile 生成与判定耦合：判定结论变了，沙箱规则跟着变；
- 非 macOS 用户仍然只有第 1 级，必须靠醒目的降级提示保持诚实；
- `read-only` 下 `bash` 回到 allow 意味着判定不再兜底，**全靠沙箱**——
  降级时必须退回 ask，这个分支不能写错；
- 沙箱让 `bash` 的失败信息变得更难懂，需要给模型可读说明；
- profile 体积与启动耗时是新的**拍的**参数。

## 局限

- **只覆盖 macOS Seatbelt**；Linux / Windows 降级到第 1 级；
- **第 2 级不限制读范围，只 deny 宪法层**——这是本级最重要的能力边界。
  M6-1 实测：只放行若干 subpath 的读白名单会让 `/bin/echo` 直接 abort（exit -6），
  二分 10 个候选根目录都定位不出缺的是哪个路径，所以读只能全局放行。
  后果是**工作区之外的普通文件仍然读得到**（含经符号链接）；
  M6-4 有一格专门如实记录这件事；
- **网络比批准的具体值粗**：Seatbelt 的过滤器只认 `*` 与 `localhost`，
  具体主机名或 IP 会被 profile 解析直接拒绝。所以"批准 `pypi.org`"在沙箱层
  只能落成"放行全部出站"；
- **沙箱只包子进程**：harness 自己的进程不在沙箱里，所以 `read_file` /
  `write_file` 这类**进程内原语**的 TOCTOU 窗口（判定通过后把路径换成符号链接）
  依然开着——M6-4 把它如实记成两条并排的用例；
- 沙箱与宿主**共享内核和文件系统**：不防内核漏洞，也不防"被允许的资源"本身
  （`boundary.md` 已写明);
- ~~`read-only` 档位下 `.git` 仍在工作区内，`git` 的副作用不在只读语义里~~——**M6-5 实测这条不成立**：只读档位下沙箱不给任何可写根，`git add` / `git commit` 会被操作系统拒绝（`Unable to create '.git/index.lock': Operation not permitted`），而 `git status` / `git log` / `git diff` 照常可用；
- 沙箱**不提供可逆性**：`bash` 写的文件仍不可撤销（M5 已界定）；
- 沙箱不能阻止工作区**内**做错事——那是第 3 道机制"恢复"的事；
- 逃逸矩阵只覆盖想到且能试的面；未覆盖的（如 `mach` 服务与 IPC、内核面）如实写明。

## 推翻条件

- ~~M6-1 探路证明 Seatbelt 在本机**拦不住**关键越界 → 改范围：把第 2 级降为
  "仅收窄 + 判定"，并把 ADR-0007 的"主平台先行"改成"主平台也不做"~~
  **（未触发：M6-1 的结论是"能拦住"，五条越界用例全部做不到且都有反向验证）**；
- Linux / Windows 成为主要使用平台 → 补 Landlock / bubblewrap 与受限令牌实现，
  复用同一 `SandboxPolicy`；
- profile 体积或启动耗时成为瓶颈 → 改成分层 profile 或按命令类型选模板。
  **M6-3 实测**：约 1 KB profile、`/usr/bin/true` 冷启动 8.5 ms/次，
  与 M6-1 的 291 B → 7.3 ms、9580 B → 19.4 ms 同一量级，**当前不构成瓶颈**；
  只有将来按工具生成上千条规则时才需要；
- 出现需要"沙箱内动态放行"（而非启动时静态限定）的真实场景
  → 重新评估 `boundary.md:191-197` 的"静态限定 + 显式授权"设计；
- 严格读白名单为什么 abort **查清了**（M6-1 如实记为"没查清"）
  → 重新评估"第 2 级不限制读范围"这条局限，能收紧就收紧。

## 相关

- [ADR-0007 · 拦截按"谁来强制"分三级](0007-sandbox-stages.md)
- [ADR-0006 · 边界内完全信任](0006-trust-boundary.md)
- [ADR-0016 · 核心工具面](0016-core-tool-surface.md)
- [ADR-0018 · 权限判定、规则文件与审批接缝](0018-permission-and-approval.md)
- [ADR-0021 · 扩展点](0021-extension-points.md)
- [能力边界](../boundary.md)
