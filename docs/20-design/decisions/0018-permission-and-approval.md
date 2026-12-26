# ADR-0018：权限判定、规则文件与审批接缝

> 状态：已定稿
> 日期：2026-12-22（2026-12-24 修订：`SideEffectEvent` 增 `snapshot_ref` 字段，`reversible` 语义随 M5 快照/undo 更新；
> 2026-12-25 修订：M5-8 把会话临时目录迁回 `$XDG_STATE_HOME/meteor/tmp/<session_id>/`、
> 新增 `snapshots/<session_id>/`，并把会话日志目录与快照目录接入 `constitutional_extra`；
> 2026-12-26 修订：M5 收尾审视——路径包含判定在 macOS 上按大小写不敏感比较、
> `sessions/` 容器新建时收紧为 `0o700`、`session.json` 的 `session_id` 必须与目录一致；
> 写明 `bash` 对宪法层的局限）

## 背景

M3 要让 [能力边界](../boundary.md) 第一次真的执行起来。开工前有七个问题必须拍板，
它们都不是"以后再定"的细节——判定入口的形状、规则文件的表达力、超时的语义
一旦选错，后面每一步都要返工。

已定的部分不重复：[ADR-0006](0006-trust-boundary.md) 定下"边界内完全信任、
边界外一次性批准、失效即拒绝"；[ADR-0016](0016-core-tool-surface.md) 定下
"结构化原语精确判定、`bash` 走二段式显式授权"；[ADR-0007](0007-sandbox-stages.md)
定下"拦截分三级，M3 只做第 1 级收窄 + 第 2 级的判定部分"。

这一篇定剩下的七个。

## 决定一：`read-only` 模式下 `bash` 走 ask，写原语仍 deny

### 考虑过的方案

1. **deny**：`read-only` 下禁止一切 `bash`。
2. **ask**：每条命令都要人批准，提示展示完整命令文本。
3. **allow**：与 `workspace-write` 一样放行，只在系统提示里请求模型别写。

### 决定

选方案 2，并补一条硬约束：

- `read-only` 下**每条 `bash` 命令 ask**，提示展示**完整命令文本**（不是摘要）；
- **写原语（`write_file` / `edit_file`）一律 deny，且不开放申请通道**——
  "只读"是这一档的人设，模型不能靠申请绕过；
- `grant_paths` / `grant_hosts` 在 `read-only` 下仍走 ask，但提示必须写明
  "只读模式下批准这个值不等于批准写"。

**注意这只针对 `read-only` 档位。** 默认的 `workspace-write` 下，
不申请任何越界资源的 `bash` 命令**直接放行、零打扰**——
这条在 M3 审查中曾经被实现成"所有档位一律 ask"，每跑一次 `ls`、跑一次测试都要人点头，
直接违反"边界内零打扰"（人会形成闭眼点允许的习惯，边界就名存实亡了）。

### 理由

- **第 1 级保证不了"只读"**：`bash` 子进程以用户身份运行，`rm` 拦不住。
  所以 deny 并不是"更安全"，只是"更没用"——只读模式连 `ls`、`git status`、
  跑测试都做不了，这个档位就没有存在的意义了；
- **把"这条命令是否只读"交给人判断，是诚实而不是装饰**。展示完整命令让人能真的判断；
- **写原语必须 deny**：它在进程内被精确判定，`read-only` 完全能保证，
  没有理由放松。允许申请就等于允许模型把"只读"变成"只读但可以写"；
- 方案 3 把边界降级成提示词，违反原则 3（边界画在接口上，不画在承诺上）。

### 代价

- 只读模式会频繁打扰人，有"闭眼点允许"的风险。
  缓解：提示展示完整命令、启动横幅写明当前档位、该档位是显式选择而非默认。

### 何时推翻

M6 的操作系统沙箱能真正强制只读时，`read-only` 下的 `bash` 回到 allow——
那时"只读"才名副其实。

## 决定二：规则文件只支持 allow / deny，三个维度

### 决定

- 位置：`~/.config/meteor/permissions.toml`，**与 `config.py` 的 `DEFAULT_CONFIG_PATH`
  同目录、同一套解析方式**（`tomllib`）。不单独引入 `XDG_CONFIG_HOME` 约定；
- `verdict` **只接受 `allow` / `deny`**：写 `ask` 直接报错并说明
  "越界默认就是 ask，无需配置"；
- 维度只有三个：`tool` / `action` / `prefix`（绝对路径目录前缀，比较前 `resolve()`）。
  不做正则、glob、表达式，**不加 `agent` 维度**；
- **`prefix` 必须是绝对路径**：相对路径会按进程 cwd 解析，而 cwd 与工作区未必相同——
  规则会在不知情的情况下指向别处（M3 审查发现的漏洞，加载时直接拒绝并说明原因）；
- 规则**永远不能豁免宪法层**：宪法层硬编码在引擎里，规则文件写什么都影响不了它；
- `prefix = "/"` + `allow` 这类"事实上关掉边界"的规则**允许写**，但构造时必须产生
  醒目警告，启动提示里也要出现。

### 理由

- **规则越像编程语言越难审计**。权限规则是宪法层的延伸，读不懂的规则等于没有规则；
- **ask 不需要配置**：越界默认就是 ask，开放这个取值只会让人误以为
  "配了 ask 就会问"，而边界内的操作本来就不问；
- **诚实提示优于禁止**：`danger-full-access` 本来就是合法档位，
  把"关掉边界"写成非法只会让人绕过检查；
- 位置与 `config.toml` 一致：用户只需要记住一个目录。

### 代价

- 表达力有限：想表达"对某个工具永远询问"做不到（默认就是 ask，所以实际不构成损失）；
- 不支持按智能体配规则。

### 何时推翻

M7 多智能体需要按智能体配规则时，加 `agent` 维度。

## 决定三：判定请求由工具声明，缺省按"无法静态解析"

### 考虑过的方案

1. **管道按工具名硬编码**：`pipeline.py` 里写 `if tool.name == "read_file": ...`。
2. **工具声明**：`Tool` 增加 `access: ToolAccess | None`，声明哪个参数是路径、是读还是写。

### 决定

选方案 2：

- `ToolAccess(action, path_args=(), opaque=False)`；`opaque=True` 表示无法静态解析（如 `bash`）；
- `path_args` 里的每个名字**必须在 `parameters.properties` 里**，构造 `Tool` 时校验，
  不满足直接抛错；
- `access is None` 等价于 `opaque=True`：**缺省走不安全的那一边**（ask / 二段式），绝不默认 allow。

### 理由

- 硬编码会让 **L2 自造工具与 MCP 工具无路可走**（ADR-0005 / M6），
  也让"新增一个工具"变成"改管道"——违反"安全在管道里，但工具要能声明事实"；
- **参数名漂移是漏洞不是瑕疵**：声明里的路径参数名被改掉，判定会静默失去路径信息，
  于是所有路径都变成"无法解析"。构造期校验把它变成响亮的错误；
- 缺省走不安全那一边，是 fail closed 在声明层的体现。

### 代价

每个内置工具要多写一行声明；声明写错会被构造期校验挡住。

## 决定四：判定超时 5 秒，审批不设超时，记账拆成两个字段

### 决定

- 判定超时固定 **5 秒**（ADR-0006 拍的数，待实测调整）；
- **人工审批不套这个超时**——两个超时语义不同；
- `Approver` 协议允许实现自带超时；默认实现**永不等待**（`DenyAllApprover` 立即拒绝）；
- 取消即拒绝（Ctrl-C 走 `ctx.cancel`）；
- 记账拆成 `decide_ms`（判定耗时）与 `approve_ms`（等人回答的耗时，无审批为 0）。

### 理由

- 判定是毫秒级纯计算，5 秒是给它的；人回答需要时间，套上去会让 `ask` 永远走不通——
  这是最容易犯的一个错；
- **把两个耗时混在一个字段里，审计时无法区分"判定慢"和"人想得久"**，
  M5 做预算分析时也用得上；
- 无回答者时立即拒绝，是 fail closed 在审批层的体现。

### 代价

终端审批可以无限期挂着；靠 Ctrl-C 与"默认不等待"兜底。

## 决定五：记账四项的审计投影放 `context/audit.py`

### 决定

形状是 `project_audit(log: EventLog) -> AuditSummary`，与 `DefaultContextAssembler` 同族；
只依赖 `types.py` 与 `EventLog`，**不导入 `permission/`**。架构守卫加一条：
`context/` 不得导入 `permission`。

### 理由

- 它是"从日志投影出统计"，和"从日志投影出模型请求"是同一类动作——
  [解耦地图](../decoupling.md) #5 列的投影家族里本来就有"审计视图"这一项；
- 放 `permission/` 会让日志层的能力反过来依赖权限层：改规则不该牵动审计。

### 代价

`context/` 里出现带"权限"字样的模块，需要在模块文档里说清它是审计视图。

## 决定六：不启用 `AgentStatus.waiting_approval`

`types.py` 里这个状态字面量已存在但无人使用。M3 **不**为了用而用：
判定事件（`verdict="ask"`）已足够让前端知道"在等审批"；
快照里的 `status` 在并行批里语义本就含糊（一个工具等审批、另一个在跑，算什么状态？）。
原则 9：真到需要那天再加，成本比现在加空壳小。M7 做 TUI 待批准队列时再定形状。

## 决定七：判定超时要真的能超时

### 问题

判定器是同步纯函数。直接 `await` 它时，**`asyncio.wait_for` 中断不了纯 CPU 死循环**——
超时永不触发，ADR-0006 的"超时即拒绝"就成了空话。

### 决定

`asyncio.wait_for(asyncio.to_thread(engine.decide, request), timeout=5.0)`。

- 仍在**进程内**（不通过子进程 / 网络），符合 ADR-0006；
- 线程无法强杀，但判定器无 I/O、规则在构造期已读完，超时后**放弃结果并拒绝**；
- 顺带好处：判定不再阻塞事件循环，同批其他工具照常跑。

### 代价

超时后判定线程可能还在跑（无副作用，只是浪费一点 CPU）；规则文件必须在构造期读完，
运行期不能再碰文件。

## 会话临时目录与快照目录（附带决定）

[能力边界](../boundary.md) 写的是"工作区 + 一个会话私有的临时目录"都在边界内，
但代码里只有前者。M3 补上；M5-8 按本节约定修正 M4 的漂移：

- `$XDG_STATE_HOME/meteor/tmp/<session_id>/`（默认 `~/.local/state/meteor/tmp/<session_id>/`），
  Windows 用 `%LOCALAPPDATA%\meteor\tmp\<session_id>\`；权限 `0o700`；
- **必须在工作区之外，判定时算作边界内**（`extra_roots`，模型可读完整工具输出）；
- **不复用会话日志目录**——那是宪法层，模型不许碰；
- M4 曾把 spill 目录放在 `<session>/tmp/`（会话日志目录内）；M5-8 迁回
  `<state_dir>/tmp/<session_id>/`，旧会话恢复时由 `migrate_legacy_temp_dir()` 迁移：
  只移动文件不删除、同名冲突保留旧文件并警告、子目录/符号链接不跟随并警告，
  迁移结果写进恢复 `warnings`；
- 新增写前快照目录 `$XDG_STATE_HOME/meteor/snapshots/<session_id>/`（Windows
  `%LOCALAPPDATA%\meteor\snapshots\<session_id>\`）：权限 `0o700`、在工作区之外、
  **模型不可读写**（M5-9 写前快照的前像与 manifest 落在这里，undo 是 harness 行为）；
- 会话日志目录（`sessions/<session_id>/`）与快照目录都通过
  `PermissionEngine(..., constitutional_extra=((session.path, "会话日志"), (session.snapshot_dir, "写前快照")))`
  接入宪法层：判定顺序在档位与规则之前，`danger-full-access` 与规则 `allow` 都救不回；
  `app/permissions.py` 的 `wire_permissions(..., session=...)` 负责装配（CLI 与 REPL 分叉都传）；
- **大小写按文件系统语义比较**（2026-12-26）：宪法层靠"路径是否落在会话目录里"拦模型，而
  macOS 的 APFS / HFS+ 默认大小写不敏感——`SESSIONS/<id>/EVENTS.jsonl` 与真实日志是同一个
  文件，`os.path.normcase` 在 POSIX 上却什么都不做，一次大小写变形就能绕过。现在
  `permission/paths.py` 在 macOS 上比较前统一 `casefold`（并做 Unicode NFC 归一化；Windows 仍用
  `normcase`；Linux 保持大小写敏感）。会话目录"不得落在工作区内"的检查走同一套比较。
  Linux 上挂载的大小写不敏感文件系统（如容器绑定挂载的 macOS 目录）不在识别范围内；
- **宪法层对 `bash` 只是尽力而为**：`bash` 没有路径声明时是黑盒，判定只看得到命令文本，
  宪法层无从知道它会碰哪个文件。在 `danger-full-access`（本就不检查）与 `workspace-write`
  （`bash` 可运行）下，模型可以用 `cat` / `rm` 触碰会话目录与快照目录。结构化工具
  （`read_file` / `write_file` / `edit_file`）的路径是参数，宪法层对它们是硬约束；
  对 `bash` 的硬约束要靠 M6 的操作系统沙箱（让这些目录对沙箱进程不可见）。
- 三个目录都在 `new_session()` 里校验"在工作区之外"并创建（`0o700`）；
  已有容器目录（如用户把状态目录指到 `/` 撞上系统 `/tmp`）不改权限，只收紧会话自己的目录。

## 记账事件（M3-1 的字段依据）

两个持久化事件，都**不投影进模型上下文**：

- `PermissionDecisionEvent`：`tool_call_id` / `tool_name` / `action` / `verdict`
  （`allow` | `deny` | `ask` | `error`）/ `reason` / `targets` / `approver` /
  `decide_ms` / `approve_ms`；
- `SideEffectEvent`：`tool_call_id` / `tool_name` / `kind` / `target` / `reversible` / `snapshot_ref`。

`verdict="error"` 只由管道在判定失效时写入——判定器本身只返回三种结论。
`reversible` 留给 M5 的快照 / undo：M5-2 起只有确实存了写前快照（`snapshot_ref` 非空）
的写才记 `true`，无快照与 `bash` 的 `process_spawn` 仍如实记 `false`。

**日志格式版本保持 1**：新事件是纯增量，没有改任何已有事件的字段。
M3 日志向后兼容 M2（能读 M2 的日志），反向不兼容（M2 代码读不了含新事件的 M3 日志）。

## 相关

- [能力边界](../boundary.md)
- [原理 05 · 权限与审批](../../10-concepts/05-permissions.md)
- [ADR-0006 边界内完全信任模型](0006-trust-boundary.md)
- [ADR-0007 拦截三级](0007-sandbox-stages.md)
- [ADR-0016 核心工具面](0016-core-tool-surface.md)
- [ADR-0008 日志是唯一事实来源](0008-log-is-source-of-truth.md)
