# M3 施工计划：工具管道 + 权限规则 + 审批

> 生命周期：M3 阶段结束时删除。结论回写 `docs/10-concepts/05-permissions.md`（新建）、
> `docs/20-design/decisions/0018-permission-and-approval.md`（新建）、
> `docs/20-design/boundary.md`、`docs/20-design/overview.md`、`docs/30-guide/debugging.md` 与
> `docs/90-roadmap.md`。

## 一、目标

**让"边界"第一次真的执行起来**。M1/M2 的管道第 4 步只是一行注释；M3 把它变成代码：

- 边界内（工作区 + 会话临时目录）**零打扰**，模型想做什么就做什么；
- 边界外**默认拒绝**，越界需要人**一次性批准具体值**，不记住、不扩大；
- 宪法层**即使人批准也不做**；
- **判定自己坏了就拒绝，会话继续不卡死**（ADR-0006）。

### 最高验收标准（两条）

1. **失效即拒绝且会话继续**：故意让判定抛异常、返回垃圾、挂起超时——三种情况下
   操作都没执行、日志里有 `verdict="error"` 的判定事件、这一轮仍能正常收尾、
   `tool_call_id` 零悬空。
2. **边界内零打扰**：工作区内的读写与命令执行，一次审批都不弹。
   （边界内还弹确认，人就会闭眼点允许，边界名存实亡。）

## 二、开工前的现状（已逐项核对代码）

| 位置 | 现状 | M3 要做什么 |
|---|---|---|
| `tools/pipeline.py` 第 4 步 | 注释占位："M3 在此处接入进程内判定与审批接缝，失效即拒绝" | 变成真实代码 |
| `types.py` | `Boundary.mode`（三档）、`allowed_hosts`、`AgentStatus.waiting_approval` **已定义但无人使用** | 让它们真的生效 |
| `types.py` 事件编解码 | `event_from_dict()` 按事件类型逐个 `elif` 分派，**未注册/未分派一律报"未定义字段"** | 新增两个记账事件时必须同步加解码分支（见 M3-1） |
| `tools/base.py` | `ToolContext` 只有 `agent_id` / `workspace` / `cancel`；现有构造点 6 处（`loop.py` 1 + 测试 5），全部关键字参数 | 增补 `boundary` / `grants` / `record`，**全部带默认值** |
| `tools/` | 只有 `read_file` + `bash` 两个原语 | 补 `write_file` / `edit_file` |
| `tools/validate.py` | 已支持 `array` / `items` / `minItems` / `maxItems`（已核实） | `grant_*` 直接可用，加 `maxItems` 即可 |
| `tools/shell.py` | `spawn_kwargs()` **不含 `env`**——子进程现在继承 harness 全部环境变量 | 新增 `child_env()` 才能真正收窄（见 M3-6） |
| `session.py` | 只有会话日志目录（宪法层）；`_ensure_outside_workspace()` 可直接照抄 | 另定会话**临时目录**（边界内），不能复用日志目录 |
| `agent/loop.py` | **280 行**（原则 1 红线 300 行） | 只加传参（约 2 行），判定与审批全部落在管道与 `permission/` |
| 架构守卫 | 7 条（`tests/test_architecture_guard.py`），`tools/` 不得导入 `agent/model/context/app` | 已加 `permission/` 三条规则（共 10 条） |
| 测试基线 | 547 passed / 2 skipped（已跑通） | 每步都要求零回归；M3-1 后 566，M3-2/3 后 659，M3-4 后 724，M3-5 后 754，M3-6/7 后为 **797 passed / 2 skipped** |

**没有 `src/meteor/permission/` 目录**——M3 新建。依赖方向按解耦地图 #4：
`tools/pipeline.py` → `permission/` → `types.py`（单向）；`permission/` 不导入任何上层。

## 三、明确不做什么

| 不做 | 理由 |
|---|---|
| 操作系统沙箱（Seatbelt / Landlock / 受限令牌） | M6；M3 只做第 1 级收窄 + 第 2 级的判定部分，并**诚实声明**当前处于第 1 级 |
| "记住这个选择" / 批准写回规则集 | 一次误点不该永久开一个口子（ADR-0006） |
| 权限规则语言（正则、glob、表达式） | 规则越像编程语言越难审计；只支持"工具名 + 动作 + 路径前缀" |
| 规则热重载 / 多套规则集切换 | 没有第二个真实场景 |
| 网络白名单的**实际强制** | 判定层只记账与拒绝；真正拦住连接要等 M6 沙箱 |
| L2 自造工具注册 | ADR-0005：核心稳定后再做 |
| 写前快照 / undo | M5；M3 只保证写原语在 metadata 里留下精确路径 |
| Web / TUI 审批界面 | M7；M3 只做终端审批 + 无人值守即拒绝 |
| 让模型修改权限规则 | 宪法层，永不 |
| 改动已有事件的字段（`ToolResultEvent` 等） | 会动 M2 的往返等价与旧日志兼容；新事件是纯增量 |

## 四、开工前要拍板的决定（写进 ADR-0018）

1. **判定请求的形状是声明式的**：`Tool` 增加 `access: ToolAccess | None`，声明"哪个参数是路径、是读还是写"，
   `opaque=True` 表示无法静态解析（如 `bash`）。工具只**声明事实**，不做判断——
   判断仍然只在管道里（解耦地图 #4 不变）。选声明式而非"管道按工具名硬编码"，
   是因为后者会让 L2 自造工具与 MCP 工具无路可走。
2. **规则优先级**：宪法层硬编码 deny > 显式 deny 规则 > ask（越界可批准） > allow（边界内）。
   规则文件只接受 `allow` / `deny`（D2）。
3. **两个超时分开**：判定超时固定 5 秒（ADR-0006，待实测调整）；**人工审批不设 5 秒上限**
   （人需要时间），但无回答者 / 异常 / 取消一律拒绝（D4）。
4. **批准的是具体值**：批准 `~/.config/app/foo.json` 不等于批准 `~/.config/`；
   授权只进本次调用的 `ToolContext.grants`，不写回规则集、不落盘。
5. **记账用事件**：`PermissionDecisionEvent`（判定与审批结论）+ `SideEffectEvent`（实际副作用），
   两者都是审计数据，**不投影进模型上下文**。
6. **会话临时目录**：边界内的"工作区 + 会话私有临时目录"目前只有前者；
   定为 `$XDG_STATE_HOME/meteor/tmp/<session_id>/`（权限 `0o700`，必须在工作区之外）。
   **不复用会话日志目录**——那是宪法层。

## 五、分步施工单

| 步骤 | 内容 | 施工单 | 依赖 | 工作量（含测试） |
|---|---|---|---|---|
| M3-0 | 开工准备：原理 05 + ADR-0018 + 本计划 + 8 份施工单 | 本文件 | — | 文档（**已完成**） |
| M3-1 | 判定与副作用的记账事件（含 `event_from_dict` 解码分支） | [step-01-audit-events.md](m3/step-01-audit-events.md) | M2 | 300–450 行（**已完成**） |
| M3-2 | 权限规则与进程内判定器（`permission/paths.py` + `rules.py` + `engine.py`） | [step-02-rules-and-engine.md](m3/step-02-rules-and-engine.md) | M3-1 | 500–700 行（**已完成**） |
| M3-3 | 管道接入判定 + 失效即拒绝（含故障注入） | [step-03-pipeline-fail-closed.md](m3/step-03-pipeline-fail-closed.md) | M3-1、M3-2 | 500–700 行（**已完成**） |
| M3-4 | 审批接缝（`ask` → 人 → 一次性具体值） | [step-04-approval-seam.md](m3/step-04-approval-seam.md) | M3-3 | 500–700 行（**已完成**） |
| M3-5 | 结构化写原语 `write_file` / `edit_file` | [step-05-write-primitives.md](m3/step-05-write-primitives.md) | M3-3 | 500–700 行（**已完成**） |
| M3-6 | `bash` 收窄（新增 `child_env()`、环境变量白名单） | [step-06-bash-narrowing.md](m3/step-06-bash-narrowing.md) | M3-3 | 300–450 行（**已完成**） |
| M3-7 | `bash` 二段式显式授权（`grant_paths` / `grant_hosts`） | [step-07-bash-grants.md](m3/step-07-bash-grants.md) | M3-4、M3-6 | 400–600 行（**已完成**） |
| M3-8 | 收尾：故障注入全矩阵、记账四项、文档回写、清理 | [step-08-closure.md](m3/step-08-closure.md) | 全部 | 文档 + 审计 |

**依赖不是全线性**：M3-5（写原语）与 M3-6 / M3-7 互不依赖，可以互换顺序；
M3-2 必须在 M3-5 之前——**不能让写原语先落地、判定后补**，那等于先放行再补边界。

工作量按 M2 的实际提交校准（M2 每步 600–1100 行含测试），M3 每步都控制在一个模块 + 它的测试内。
M3-6 略小于其他步：它改的是既有 `shell.py` / `bash.py`，不加新模块。

## 六、施工中已知的坑（每条都对应代码现状）

1. **新事件忘了加 `event_from_dict` 解码分支**：`event_from_dict()` 按事件类型逐个 `elif` 分派，
   新事件不加分支会被"未定义字段"检查拒绝，M2 的往返测试立刻红（见 M3-1）。
2. **`targets` 读回变 `list`**：顶层字段没有 `metadata` 那样的 `__type__` 标签，
   解码分支必须显式 `tuple(...)`。
3. **把 5 秒超时套到人工审批上**：判定是毫秒级计算，5 秒是给它的；人回答需要时间，
   套上去会让 `ask` 永远走不通。两个超时必须分开。
4. **`spawn_kwargs()` 不含 `env`**：只改它等于没收窄，子进程仍继承全部环境变量；
   必须新增 `child_env()` 并在 `bash.py` 显式传 `env=`（见 M3-6）。
5. **符号链接逃逸**：`workspace/link -> ~/.ssh`。判定前必须 `resolve()`，
   并且**工具要使用判定返回的规范化路径**，不能自己再解析一次
   （`read_file` 现在就是自己 `_resolve_path()` 的，写原语要改）。
6. **判定与执行之间的 TOCTOU 窗口**：判定通过后、执行前路径被替换。第 1 级消不掉，
   文档要诚实写明，别假装没有。
7. **并行工具批里的并发审批**：一批 3 个工具同时 `ask`，终端提示会叠在一起。
   审批接缝必须串行化。
8. **拒绝导致 `tool_call_id` 悬空**：拒绝必须走"返回 `ToolResultBlock`"这条路，
   绝不能抛异常——抛异常会打断循环。
9. **判定失效时把会话带崩**：失效要转成"这次操作被拒绝"，不是"这一轮报错"。
10. **规则文件落在工作区里**：宪法层直接失效。照抄 `session.py` 的 `_ensure_outside_workspace()`，
    用测试断言位置，别只靠约定。
11. **会话临时目录没定义**：边界写的是"工作区 + 会话私有临时目录"，代码里只有前者。
    先在 ADR-0018 定位置，再写代码；别复用会话日志目录（宪法层）。
12. **`loop.py` 300 行红线**：审批等待、拒绝分支都不许进循环，用事件表达。
13. **模型把一次性批准当成永久规则**：拒绝与批准的文案都要写明"仅本次"。
14. **收窄剔太狠或太松**：用白名单而不是黑名单；必须有一条测试断言子进程环境里没有 API key。
    同时诚实说明：保留 `HOME` 就等于保留读 `~/.ssh` 的能力，第 1 级防不住这个。
15. **`read-only` 模式下的 `bash`**：第 1 级无法保证"只读"（`rm` 拦不住）。结论见 D1：ask，不是 deny。
16. **`ctx.record is None`**：管道单测直接调 `execute_tool_call`，没有句柄；
    记账要判空跳过，不能崩。
17. **同步判定器拦不住超时**：`asyncio.wait_for` 中断不了纯 CPU 计算，
    必须放进 `asyncio.to_thread` 再包超时（D7）。
18. **`path_args` 与参数名漂移**：声明里的路径参数名不在 `parameters.properties` 里，
    判定会静默失去路径信息——构造 `Tool` 时校验（D3）。

## 七、已拍板的设计决定（D1–D7）

> 判据：边界宁可窄一点、诚实一点；能靠结构保证的就不靠约定；只加现在用得上的间接（原则 9）。
> 每条都写明**代价**与**什么条件下会推翻**——决定不是永久的，但推翻要有理由。
> 这七条会在 M3-0 写进 ADR-0018。

### D1 · `read-only` 模式下的 `bash`：ask，不是 deny

- `read-only` 下**每条命令 ask**，批准的是**这一条命令**，提示展示**完整命令文本**（不是摘要）；
- 写原语（`write_file` / `edit_file`）在 `read-only` 下**一律 deny**，不开放申请通道——
  "只读"是人设的硬约束，模型不能靠申请绕过；
- `grant_paths` / `grant_hosts` 在 `read-only` 下仍走 ask，但提示要写明
  "只读模式下批准这个值不等于批准写"；
- **理由**：第 1 级保证不了"只读"（`rm` 拦不住），所以 deny 并不是"更安全"，只是"更没用"——
  只读模式连 `ls` / `git status` / 跑测试都做不了。把"这条命令是否只读"交给人判断，
  是**诚实**而不是装饰；
- **代价**：只读模式会频繁打扰人，有"闭眼点允许"的风险。缓解：提示展示完整命令、
  启动横幅写明当前档位、该档位是显式选择而非默认；
- **何时推翻**：M6 的操作系统沙箱能真正强制只读时，`read-only` 下的 `bash` 回到 allow
  （那时"只读"才名副其实）。

### D2 · 规则文件：与 `config.toml` 同目录的独立 TOML，只允许 allow / deny

- 位置：`~/.config/meteor/permissions.toml`，与 `config.py` 的 `DEFAULT_CONFIG_PATH`
  **同目录、同一套解析方式**（`tomllib`）。**不单独引入 `XDG_CONFIG_HOME`**——
  `config.py` 现在用的是 `Path.home() / ".config"`，权限文件另起一套约定只会让人找不到；
- `verdict` **只接受 `allow` / `deny`**：写 `ask` 直接报错并说明"越界默认就是 ask，无需配置"；
- 维度只有三个：`tool` / `action` / `prefix`（绝对路径目录前缀，`resolve()` 之后比较）；
  不做正则、glob、表达式；**不加 `agent` 维度**（M7 真需要时再加）；
- 规则**永远不能豁免宪法层**：宪法层硬编码在引擎里，规则文件写什么都影响不了它；
- `prefix = "/"` + `allow` 这类"事实上关掉边界"的规则**允许写**，但构造时必须产生醒目警告，
  启动提示里也要出现——`danger-full-access` 本来就是合法档位，诚实提示比禁止更符合原则 3；
- **代价**：只有 allow / deny 两种表达力，用户想"对某个工具永远询问"表达不了
  （默认就是 ask，所以实际不构成损失）；
- **何时推翻**：M7 多智能体需要按智能体配规则时，加 `agent` 维度。

### D3 · 判定请求形状：工具上声明式 `access`，缺省按"无法静态解析"

- `Tool.access: ToolAccess | None`；`path_args` 里的每个名字**必须在 `parameters.properties` 里**，
  构造 `Tool` 时校验，不满足直接抛错——参数名一改，判定会静默失去路径信息，
  那是漏洞不是瑕疵；
- `access is None` 等价于 `opaque=True`：**缺省走不安全的那一边**（ask / 二段式），绝不默认 allow；
- **理由**：把判断按工具名硬编码在管道里，会让 L2 自造工具与 MCP 工具无路可走，
  也让"新增一个工具"变成"改管道"；
- **代价**：每个内置工具要多写一行声明；声明写错会被构造期校验挡住。

### D4 · 人工审批不设固定超时，但必须记账

- 判定超时 5 秒（ADR-0006，待实测）；**审批不套这个超时**——两个超时语义不同，
  混用会让 `ask` 永远走不通；
- `Approver` 协议允许实现自带超时；**默认实现永不等待**（`DenyAllApprover` 立即拒绝）；
- 取消即拒绝（Ctrl-C 走 `ctx.cancel`，取消链路已核对 `app/turn.py`）；
- 记账拆成两个字段：`decide_ms`（判定耗时）与 `approve_ms`（等人回答的耗时，无审批为 0）——
  混在一个 `duration_ms` 里，审计时无法区分"判定慢"和"人想得久"，M5 做预算分析也用得上；
- **代价**：终端审批可以无限期挂着；靠 Ctrl-C 与"默认不等待"兜底。

### D5 · 记账四项的审计投影放 `context/audit.py`

- 形状：`project_audit(log: EventLog) -> AuditSummary`，与 `DefaultContextAssembler` 同族——
  解耦地图 #5 列的投影家族里本来就有"审计视图"这一项；
- 只依赖 `types.py` 与 `EventLog`；**不导入 `permission/`**——审计不该知道规则怎么写，
  改规则不该牵动审计；架构守卫加一条 `context/` 不得导入 `permission`；
- **理由**：它是"从日志投影出统计"，和"从日志投影出模型请求"是同一类动作；
  放 `permission/` 会让日志层的能力反过来依赖权限层；
- **代价**：`context/` 里出现带"权限"字样的模块，需要在模块文档里说清它是审计视图。

### D6 · 附带：`AgentStatus.waiting_approval` 在 M3 不启用

- `types.py` 里这个状态字面量已存在但无人使用。M3 **不**为了用而用：
  判定事件（`verdict="ask"`）已足够让前端知道"在等审批"；快照里的 `status`
  在并行批里语义本就含糊（一个工具等审批、另一个在跑，算什么状态？）；
- 原则 9：真到需要那天再加，成本比现在加空壳小；
- **何时推翻**：M7 做 TUI 的待批准队列时（那时才知道真正需要什么形状）。

### D7 · 附带：判定超时要真的能超时

- 判定器是同步纯函数，**直接 `await` 它，`asyncio.wait_for` 拦不住纯 CPU 死循环**——
  超时永不触发，ADR-0006 的"超时即拒绝"就成了空话；
- 做法：`asyncio.wait_for(asyncio.to_thread(engine.decide, request), timeout=...)`。
  线程无法强杀，但判定器无 I/O、规则在构造期已读完，超时后放弃结果并拒绝；
  顺带好处：判定不再阻塞事件循环，同批其他工具照常跑；
- 仍在进程内（不通过子进程 / 网络），符合 ADR-0006。

## 八、阶段完成的判断标准（路线图三问）

1. **它能跑吗？** 全套测试绿灯，`basedpyright` 0 error / 0 warning，`loop.py` 仍 ≤ 300 行；
2. **它讲得清吗？** 原理 05 + ADR-0018 + 调试指南齐全，Markdown 0 断链；
3. **它验证了吗？** 真实跑一次"边界内零打扰 → 越界 ask → 批准 → 判定崩溃 → 会话继续"，
   用 X 光片看过被拒绝的那一轮请求确实带着可读的拒绝说明。
