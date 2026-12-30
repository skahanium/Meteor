# 路线图

> 状态：草稿

## 当前进度

| 阶段 | 内容 | 状态 |
|---|---|---|
| 准备 | 项目骨架、工具链、文档体系 | 已完成 |
| M0 | 假模型服务器 + 请求抓包 + 重放 | **已完成** |
| M1 | 最小循环 + 最小原语（bash / read_file）+ DeepSeek 流式 + 取消 | **已完成** |
| M2 | 事件日志 + 恢复 + 分叉 | **已完成** |
| M3 | 工具管道 + 权限规则 + 审批 | **已完成** |
| M4 | 上下文装配 + 压缩 | **已完成**（2026-12-23；2026-12-24 复盘收口） |
| M5 | 可靠性：重试、预算、中断、截断保护、可逆性 | **已完成**（2026-12-26；收尾审视修复后收口） |
| M6 | hooks → skills → MCP；拦截第 2 级（macOS Seatbelt + 降级验证） | **已完成**（2026-12-26；M6-13 收尾审视修复后收口） |
| M7 | 多智能体完整；自造工具 L2；拦截第 3 级接口；前端换 Textual TUI | **已完成**（2026-12-29；M7-16 收尾审视修复后收口） |
| 增补 | API Key 配置档案：系统钥匙串为主、0600 文件回退、`meteor keys` 与 TUI `/keys` 热切换（[ADR-0027](20-design/decisions/0027-api-key-storage.md)） | **已完成**（2026-12-30） |

## 每个阶段做什么、学什么

### M0 · 假模型与抓包

**做什么**：实现一个假的 Chat Completions 服务器（按剧本回复、录制每个请求），
加上一个能打印"模型这一轮看到了什么"的工具。

**为什么放最前面**：它让后面每一步都可验证——不花一分钱，就能看清模型实际收到的东西。
这是调试 agent 最实用的手段。

**学到**：模型的请求长什么样；harness 与模型之间的协议边界。

**交付**（2026-12-20 完成）：

- `script.py`：剧本加载与校验、导出、往返自检；
- `fake_model.py`：非流式与流式回复（含流式故障）、原子并发序号、前缀缓存模拟与 usage 覆盖、抓包；
- `capture.py`：X 光渲染器（含 `tools`/`model` 前缀失效检测、缓存命中率账本）；
- 138 个测试（全套 ~1.6s），类型检查 error 0 / warning 0；
- 长期文档：[测试指南](30-guide/testing.md)；
- 原理 02 的实验数据换成了 Meteor 自己的抓包。

**额外要求**：抓包必须记录 usage 的**缓存拆分**（缓存读取 / 缓存写入 / 未命中）。
调研发现：不考虑缓存计费，成本结论的符号都可能反转
（结论已回写进 [ADR-0014](20-design/decisions/0014-context-edit-scheduling.md)：
成本比较必须带缓存拆分）。

### M1 · 最小循环

**做什么**：`run_agent` 循环 + `bash` 与 `read_file` 最小原语（[ADR-0016](20-design/decisions/0016-core-tool-surface.md)）+ DeepSeek Chat Completions 适配器（含 `ReasoningBlock`、`cache_key`、回环绕过代理，[ADR-0002](20-design/decisions/0002-first-model-protocol.md)）+ 流式输出 + `asyncio` 取消 + 终端 REPL。
手写参数校验。同时做 JSON 模式作为第二个事件消费者（见 [ADR-0011](20-design/decisions/0011-frontend-architecture.md)）。

**目标**：循环能一屏读完，并且**从第一天就是"每个智能体一个循环"的形状**。

**学到**：agent 的本质（[原理 01](10-concepts/01-agent-loop.md)）；工具管道与最小原语（[原理 03](10-concepts/03-tools.md)）。

**交付**（2026-12-21 完成）：

- `types.py` / `cancel.py`：2026 内容块（含 `ReasoningBlock`）、自描述事件流与树形 `CancelToken`；
- `model/`：`ModelProvider` 接口与 DeepSeek Chat Completions 流式适配器（缓存字段归一化、回环绕过代理、全链路取消）；
- `tools/`：手写 JSON Schema 校验器、首尾保留截断、统一执行管道、`read_file` / `bash` 最小原语与轻层跨平台 `ShellProvider`；
- `context/`：`EventLog` 接缝（内存实现）与确定性上下文投影（同 turn 保留推理块、跨 turn 剥离）；
- `agent/`：一屏可读的 `run_agent`（280 行，≤ 300 行红线）、带故障隔离的轻量 `EventStream` 与 `AgentSnapshot`；
- `config.py` / `app/`：配置加载、双前端消费者（`--json` 与 `prompt-toolkit`/`rich` REPL）、共享取消辅助 `turn.py` 及 CLI 入口；
- 300 个自动化测试（+ 2 个默认跳过的 DeepSeek 真实冒烟测试），`basedpyright` 0 error / 0 warning；
- 长期文档：[原理 03 · 工具](10-concepts/03-tools.md)、[调试指南](30-guide/debugging.md)，并用真实 `meteor` 抓包替换原理 02 数据、删除 `notes/m0_demo.py`；
- **M1 复盘修复**（`tests/test_m1_review_fixes.py` 回归覆盖）：

  | 问题 | 修复 |
  |---|---|
  | 前端监听器抛异常会打断核心循环并留下悬空 `tool_call_id` | `EventStream.emit()` 捕获异常、记入 `listener_errors`，并在原事件之后追加 `ErrorEvent` |
  | 日志序号可被调用方覆盖而产生重复 `seq` | `EventLog.append()` 始终重新分配序号（重放/恢复/分叉的前提） |
  | 工具返回非 `ToolResult` 时管道抛出未捕获异常 | 管道第 5b 步校验返回契约，违反时转成可读错误结果 |
  | JSON 模式被迫加载 `prompt_toolkit` | 共享取消辅助抽到 `app/turn.py`，两个前端各自独立 |
  | 非交互终端下 REPL 反复空转 | 无 TTY 且未显式传 `session` 时明确报错并返回退出码 2 |
  | 假模型残留已无引用的 `next_step()` | 删除，只保留原子分配序号的 `claim_step()` |

### M2 · 事件日志

**做什么**：事件编解码对称化（`to_dict` ↔ `from_dict`，metadata 类型保真）、
append-only JSONL 落盘（`FileSessionLog`）、会话身份与目录约定、
恢复（读日志 → 重建句柄 → 不变量校验）、分叉（复制前缀，原日志不动）、CLI 接线。

**明确不做**：日志轮转/保留策略、跨进程并发写、凭证落盘、原文件内分支索引、TUI 会话树。

**学到**：为什么日志是唯一事实来源（[ADR-0008](20-design/decisions/0008-log-is-source-of-truth.md)、
[原理 04](10-concepts/04-session-log.md)）；重放、恢复与分叉都是"换一种投影方式"。

**最高验收标准**：**恢复后投影等价**——多轮多工具会话落盘后由新进程读回，
投影出的 `ModelRequest` 与原进程逐字段相同。

**交付**（2026-12-22 完成）：

- `types.py`：事件编解码对称化——`to_dict()` ↔ `event_from_dict()` 严格互逆，
  `metadata` 里的 `Path` / `tuple` 用 `__type__` 标签保真；`LOG_FORMAT_VERSION = 1`；
- `context/log.py`：`FileSessionLog`（append-only JSONL、首行格式头、尾部半行容错、
  中间行损坏报错、`seq` 续接、turn 边界 `fsync`）与 `read_events_readonly()`（只读解析）；
- `session.py`：会话身份与目录约定（XDG / LOCALAPPDATA、权限 `0o700`、
  **主动拒绝落在工作区之内的会话目录**）；
- `context/recovery.py`：`validate_log()` 校验四条不变量（`seq` 严格连续、
  `tool_call_id` 零悬空、turn 成对、血缘自洽），只报告不抛异常、问题一次报全；
- `agent/recovery.py`：`restore_agent()` 读日志 → 校验 → 重建句柄，
  返回显式持有日志所有权的 `RestoredAgent`；
- `context/fork.py` + `agent/fork.py`：`ForkPoint` / `ForkView`（只读，`append()` 抛错）
  与 `fork_agent()`（复制前缀进新会话，**原日志一字不动**）；
- `app/session_wiring.py` + `app/cli.py`：前端只调公开入口；
  `--session` / `--resume` / `--fork-at` / `--list-sessions` / `--state-dir`，
  REPL 的 `/sessions` 与 `/fork <N>`，JSON 模式的 `session_restored` 事件；
- **最高验收标准成立**：多轮多工具会话落盘后由新进程读回，
  投影出的 `ModelRequest` 与原进程**逐字段相同**；
- 真实跑通"建会话 → 中断（尾部半行）→ 恢复 → 分叉"，X 光片确认恢复后的请求带着完整历史；
- 547 个自动化测试（+ 2 个默认跳过的 DeepSeek 冒烟测试），`basedpyright` 0 error / 0 warning，
  架构守卫 7 条全过，`loop.py` 仍 280 行；
- 长期文档：[原理 04 · 会话日志](10-concepts/04-session-log.md)、
  [ADR-0017](20-design/decisions/0017-session-storage-and-fork.md)、
  [调试指南](30-guide/debugging.md) 的"查会话恢复与分叉的问题"一节、
  [能力边界](20-design/boundary.md) 的会话日志实际存放位置。

**M2 复盘修复**：

| 问题 | 修复 |
|---|---|
| `RestoredAgent.session_id` 返回的是智能体 id 而非会话 id | 改为持有真实会话 id，另加 `agent_id`；多智能体日志里混用会让 `--resume` 找错目录 |
| 严格模式静默接受"尾部半行被丢弃" | 新增 `allow_truncated_tail=False` 可拒绝；格式版本不匹配与中间行损坏仍无开关 |
| `validate_log` 假定输入按 `seq` 升序但文档未说明 | 写进签名文档：它检查的正是序号连续性，不能替调用方排序 |
| 分叉切点"回退到 turn 起点"是错的 | 真实循环里用户消息写在本轮 `turn_started` **之前**，回退会把第一问也切掉；改为直接按用户消息 `seq` 切 |
| 分叉打开源日志会顺手修复尾部半行，**改写了原文件** | 新增 `read_events_readonly()`，分叉只读源日志；原文件哈希断言守住"一字不动" |
| 日志头校验有两份实现 | `FileSessionLog._validate_header` 复用模块级 `_validate_header_line` |
| CLI 启动 REPL 漏传 `session_info` / `state_dir`，导致 `/fork` 报未落盘 | `_run_with_session()` 补全传参；REPL `/fork` 切换分支时重新绑定 `ReplRenderer` 并接管并关闭新分支日志句柄 |
| `--resume` / `--session` / `--fork-at` 覆盖 `session.json` 中的 `model` / `workspace`，且漏传 `max_output_chars` | 改为 `CLI 显式参数 > session.json > 默认值`，并透传 `max_output_chars`；CLI 统一捕获 `RecoveryError` / `SessionError` 返回退出码 2 |
| `read_events_readonly()` 会误吞带换行符的损坏末行，且未处理截断的多字节 UTF-8 | 改为按字节判断仅“无末尾换行”的末行才视作崩溃残行跳过，其余损坏一律抛 `LogCorruptedError` |
| 恢复/分叉后 `handle.step` 归零；`session_id` 未校验路径穿越；`metadata` 的 `path`/`tuple` 标签未严格校验 | 恢复与分叉按历史 `AssistantMessageEvent` 数量接续 `step`；`session_path()` 拒绝空串与路径穿越；严格校验 `metadata` 类型标签 |
| 跑测试会往本机 `~/.local/state/meteor/sessions` 写入测试会话 | 新增 `tests/conftest.py` 自动隔离 `XDG_STATE_HOME` / `LOCALAPPDATA`，并补全 `overview.md` 与架构守卫 |

### M3 · 工具管道与权限

**做什么**：补齐结构化写原语（`write_file` / `edit_file`）、完整的工具管道（校验 → 权限 → 执行 → 截断 → 记录）、
收窄（控制传给子进程什么）、判定（allow / deny / ask）、`bash` 二段式显式授权接缝、审批接缝（失效即拒绝）。

**学到**：拦截与恢复各管什么（[能力边界](20-design/boundary.md)）；
第 1 级为什么可靠、它做不到什么。

**额外要求**（来自 [ADR-0006](20-design/decisions/0006-trust-boundary.md) 的"判定失效时的语义"）：

- 判定**必须在进程内**，不通过子进程或网络；
- 判定崩溃 / 超时（默认 5 秒）/ 返回格式错误——**一律拒绝**，会话继续不卡死；
- **故障注入测试**：故意让判定抛异常、返回垃圾、挂起，断言操作被拒绝且会话不崩；
- 日志记录四项：判定调用次数、结论、会话是否完成、是否有实际副作用。

**交付**（2026-12-22 完成）：

- `types.py`：两个持久化审计事件——`PermissionDecisionEvent`（`verdict` 含 `error`、
  `decide_ms` 与 `approve_ms` 分开记）与 `SideEffectEvent`（`reversible` 如实记 `False`）；
  `LOG_FORMAT_VERSION` 保持 1（纯增量，M3 日志向后兼容 M2）；
- `permission/`（新建，只依赖 `types.py`）：`paths.py`（`resolve()` 后比较、防符号链接逃逸、
  拒绝前缀陷阱）、`rules.py`（三维度规则集，只接受 `allow` / `deny`，规则文件不得落在工作区内）、
  `engine.py`（进程内判定器，宪法层硬编码，优先级 宪法层 > read-only 写/执行 > 规则 deny >
  规则 allow > ask > allow）、`approval.py`（审批协议 + `DenyAllApprover`）；
- `tools/`：`ToolAccess` 声明式字段 + 构造期校验 `path_args`；`ToolContext` 增
  `boundary` / `engine` / `approver` / `grants` / `resolved_paths`；
  管道第 4 步实现判定与失效即拒绝（判定放 `to_thread` + `wait_for`，纯 CPU 死循环也能超时）；
  新增 `write_file`（原子替换、拒绝二进制、不静默截断）与 `edit_file`（唯一精确匹配）；
  `shell.py` 新增 `child_env()`（环境变量白名单 + 敏感变量族双保险）；
  `BASH_SCHEMA` 加 `grant_paths` / `grant_hosts`（二段式显式授权）；
- `context/audit.py`：审计投影 `project_audit()`，四项一起报，不导入 `permission/`；
- `app/`：`approver.py`（`TerminalApprover`，取消感知、只展示具体值）、
  `permissions.py`（`wire_permissions()` 装配）、`banner.py`（诚实告知当前拦截级别）、
  CLI `--permission-mode`；
- 文档：[原理 05](10-concepts/05-permissions.md)、
  [ADR-0018](20-design/decisions/0018-permission-and-approval.md)、
  [事件类型字典](40-reference/events.md)、
  [调试指南](30-guide/debugging.md)的"查权限问题"一节；
- 842 个自动化测试（+ 2 个默认跳过的 DeepSeek 冒烟），`basedpyright` 0 error / 0 warning，
  架构守卫 12 条全过，`loop.py` 仍 286 行（红线 300）。

**M3 复盘修复**（每条都有回归测试）：

| 问题 | 修复 |
|---|---|
| 规则 `allow` 排在 `ask` 之后，永远不生效 | 优先级改为 宪法层 > read-only > 规则 deny > **规则 allow** > ask > allow |
| 内置工具未声明 `access`，边界内读取也被询问 | `read_file` / `write_file` / `edit_file` / `bash` 各自声明；加测试遍历内置工具断言都有声明 |
| 相对路径按进程 cwd 解析，边界形状随 cwd 漂移 | 判定器以**工作区**为基准解析相对路径；加测试"把 cwd 指到别处判定不变" |
| 判定与执行各算各的路径（TOCTOU） | 管道把判定用过的规范化路径经 `resolved_paths` 交给工具，工具不再自己 `resolve()` |
| 副作用记账放在返回契约校验之前 | 对违约的返回值记账等于伪造历史——记账移到契约校验之后 |
| "失败不留半截文件"的用例是空转的 | 补一条用只读目录制造真实写入失败的用例，注入"替换失败且不清理"后 8 条测试变红 |
| **边界内的 `bash` 也被强制审批**（阶段审查发现） | 实现超出了 ADR-0018 决定一的范围（那只规定 `read-only` 档位）。默认档位下每跑一次 `ls` 都要人点头，违反"边界内零打扰"；改为不申请越界资源的命令直接放行 |
| 规则的相对 `prefix` 按进程 cwd 解析 | 与"相对路径按 cwd 解析"同源，但发生在规则加载这条路径上；改为加载时拒绝并说明原因 |
| 审批提示在有命令但无具体值时误导人 | 写"不碰具体路径"但命令明明可能碰；改为"批准的是上面这条命令本身——请确认它确实只读" |
| `read-only` 判定顺序错位 | opaque 检查曾排在 read-only 之前，只读档位下的写原语可能走到 ask 而非 deny；read-only 判定提前 |

**必须说清的局限**（M3 当时）：只有第 1 级（收窄）+ 判定，**没有操作系统沙箱**。
传了 `HOME`，`bash` 子进程就能读 `~/.ssh`；`grant_*` 只是记账与提示，不是强制。
启动横幅、工具说明书、ADR-0016 三处都写明了这一点。**这一条在 M6 已部分兑现**：
第 2 级（macOS Seatbelt）已实装，第 2 级生效时 `grant_*` 进本次子进程的沙箱策略；
降级到第 1 级时局限照旧，横幅如实说明。

### M4 · 上下文装配与压缩

**做什么**：系统提示分段、工具输出截断策略、上下文清理的**机制**（标记、清扫、活锁检测、摘要事件）。

**M4 要先做一个 2×2 小实验**：用支持前缀缓存模拟的假模型与 DeepSeek，对同一任务比较
"清扫决策（LazySweep vs 模型自管）× 标记来源（确定性规则标记 vs 模型显式标记）"的完成率、轮数、
**带缓存拆分的真实输入成本**与活锁次数。**这个实验的结果决定 [ADR-0014](20-design/decisions/0014-context-edit-scheduling.md)
里"由谁做"的结论**。实验后定稿为**交给模型**（无显著成本差异时按 ADR-0006 的核心立场选择）；
2026-12-24 复盘修正实验与租金公式后重跑并修订了证据，详见 ADR-0014。

**学到**：前缀稳定与缓存；清理为什么不删历史（[原理 02](10-concepts/02-context-assembly.md)）。

**交付**（2026-12-23 完成；2026-12-24 复盘修复后收口）：

- `context/marks.py`：四类确定性标记（已被取代 / 已过期 / 重复 / 相似），零模型调用、零 I/O；
  畸形 `metadata` 跳过并**记警告**（M4-2，M4-8 补警告）；同一目标只记一条标记；
- `context/sweep.py`：租金账本与买断判定，**状态从日志重算**（恢复会话后一致）：
  租金从**标记落账**之后的模型调用起算；两种触发方式 `lazy_sweep` / `model_self`；
  只扫真实存在的工具结果；清扫摘要的路径可从标记或工具结果 metadata 取（模型显式标记
  `paths` 为空时仍能喂活锁检测）（M4-4）；
- `context/livelock.py`：活锁检测（清扫后 2 个用户轮次内同路径重读）、提示与暂停；
  暂停**落日志**，恢复会话后不丢（M4-5）；
- `context/assembler.py`：按 `tool_call_id` **成对跳过**（同批未标记的结果保留）；
  `CompactingAssembler` 在装配器里触发压缩，**循环不感知**（原则 1）；
  `cache_breakpoints` 填在稳定前缀末尾（M4-7）；
- `tools/truncate.py` + `tools/pipeline.py` + 循环接线：按类型分档的截断策略
  （文件 20000 / 命令 12000 / 错误 4000）**在真实循环默认生效**（`max_output_chars=None`），
  完整输出落盘到会话私有临时目录（M4-6 当时是 `<session>/tmp`；M5-8 按 ADR-0018 迁到 `<state_dir>/tmp/<session_id>/`，0o700、在权限边界内）并在截断提示里给出路径；
- `tools/context_control.py`：`mark_context` / `sweep_context` 两个模型自管原语，
  **默认注册**（ADR-0014 定稿"交给模型"）、零打扰、按 `tool_call_id` 寻址；
- **默认接线（四处）**：句柄默认装配器带压缩、默认触发 `model_self`、上下文工具默认注册、
  **恢复与分叉的默认装配器同样是 `CompactingAssembler`**——缺一，"交给模型"在产品路径上就不存在；
- `types.py`：新增 `CompactionPausedEvent`、`SweepRequestedEvent`，
  `MarkKind` 增 `explicit`；`LOG_FORMAT_VERSION` 保持 1（纯增量）；
- **ADR-0014 定稿并复盘修订**："由谁做"= **交给模型**（框架保留零成本的确定性标记与
  活锁检测）；2×2 实验**修正后重跑**（全部 12 格都发生清扫、T3 四格各命中 1 次活锁），
  结论改为"模型自管与 LazySweep 无显著成本差异（逐任务 -2.4%～+8.2%）"，
  默认按核心立场选择交给模型；代价与推翻条件都已写入；
- 1082 个自动化测试（+ 2 个默认跳过的 DeepSeek 冒烟），`basedpyright` 0 error / 0 warning，
  架构守卫 14 条全过，`loop.py` 291 行（红线 300）；
- 长期文档：原理 02（压缩机制、断点、故障注入、修正后实验表）、原理 03（上下文控制原语）、
  ADR-0014（定稿并修订）、事件类型字典、调试指南、术语表、设计总览、开发/测试指南。

**M4 复盘修复**（2026-12-24 阶段审查，每条都有回归测试）：

| 问题 | 修复 |
|---|---|
| **M4-6 分档截断没接进真实循环**：`loop.py` 始终传默认 `max_output_chars=20000`，命令档 12000 / 错误档 4000 在真实会话中永远不生效；`full_output_dir` 无人传，"完整输出落盘提示"在生产路径不存在 | `max_output_chars` 默认改为 `None`（自动分档，配置/句柄/会话接线全链路）；`AgentHandle.full_output_dir` 由会话接线指向 `<session>/tmp` 并在权限判定里作为边界内 `extra_roots`；循环透传；真实 `run_agent` 端到端回归 |
| **租金起点算错**：累计租金按"目标事件之后的调用次数"算，标记落账前的调用也被收租；在旧日志上补跑标记会高估租金并提前误扫 | 改为从**最早一条标记事件**之后计调用次数；新增"标记前有 15 次调用、标记后 0 次 → 不扫"回归 |
| **模型自管下活锁检测失明**：`mark_context` 工具点名的标记 `paths=()`，清扫摘要路径为空，压缩后重读无法命中 | 清扫摘要路径从被扫工具结果的 `metadata["path"]` 兜底提取；新增模型自管清扫→重读命中活锁的回归 |
| **恢复 / 分叉会话压缩静默失效**：`restore_agent` / `fork_agent` 默认退回只投影的 `DefaultContextAssembler` | 两者默认与句柄一致用 `CompactingAssembler`；恢复 / 分叉回归测试钉死 |
| **2×2 实验不可复现**：A 格调用未注册的上下文工具（错误结果进成本账）、C 格被剧本的 `mark_context` 污染、T3 重读路径与标记理由不一致、步数不足以让修正后的 LazySweep 跨过买断价、活锁命中计数调用了已去重的检测器恒为 0、`--all` 只跑 T1 | 剧本按格隔离自管步骤并把自管提前到确认重复之后；T3 两次都读 `m0.py`；16 步小增量；活锁计数改看 `CompactionPausedEvent`；`--all` 跑 3 任务 × 4 格；ADR-0014 数字整体重跑更新 |
| **重复 / 相似标记漏标**：三条相同输出只标第一条，中间那条被漏成"看起来还在用" | 重复与相似均始终更新"最新一条"，所有更早的都被标 |
| **`saved_tokens_estimate` 高估**：同一条助手消息里保留的正文与其它调用也被算进"省下的 token" | 只算被扫结果 + 被丢掉调用块的参数；整条消息被清空时才按整条算 |
| **文档与代码漂移**：README 仍写 M2；ADR 索引称 0014 部分待定；原理 02 仍说"四个工具 / 第三个声音未实现"且实验数字过期；开发指南说架构守卫 12 条；工具成本写着已过时的 242/498/+15% | 全部按治理规则回写：状态、实验数字（当前工具说明书 327/582/842，+44.7%）、守卫 14 条、索引与目录树 |

**必须说清的局限**：

- **2×2 实验全部是假模型估算**（`estimate_tokens`，4 字符 1 token），
  **没有真实后端实测**（本机没有 DeepSeek API Key）。结论按"估算排序"使用，不报绝对成本；
- 实验里"模型"是按剧本回话的假模型，**没有真实模型的能力与遗忘**——
  真实模型会不会主动调上下文工具、会不会误清，都还没有验证；
- 修正后的实验显示模型自管与 LazySweep **无显著成本差异**（不是模型自管更省）；
  默认选择交给模型依据的是"无显著差异时按核心立场（ADR-0006）选择"；
  模型调用上下文工具不是免费的（多一轮模型调用：模型自管下约 +2～3%，
  LazySweep 下模型标记 +16～24%）；
- 买断价按"之后的内容"算，**中段的小条目几乎扫不动**——
  压缩不会显著缩小上下文，想省 token 得靠"别读那么多"；
- `bash` 绕道读文件（`sed` / `python -c`）**活锁检测追踪不到**（ADR-0016 的诚实界定）。

**额外要求**（来自 [ADR-0014](20-design/decisions/0014-context-edit-scheduling.md)，已定稿）：

- **标记与清扫分开**：标记廉价（记日志），清扫昂贵（破坏缓存）；
- **清扫时机按"租金 vs 买断"**：累计租金 ≥ 一次重算成本时才清扫；
- **优先清竞争性内容**（已被取代的、重复的、相似的），而不是只清"旧的"；
- **活锁检测**：记录被压缩掉的文件路径；压缩后 2 轮内被重读 → 发提示并暂停压缩；
- 压缩后写一条"压缩摘要"日志事件（涉及哪些路径、哪些被保留）。

### M5 · 可靠性

**做什么**：模型调用的重试/退避/降级、预算（轮数/token/成本）、中断清理、
截断保护（整批工具不执行）、快照/undo。

**学到**：为什么"99% 的代码在循环之外"（[原理 06](10-concepts/06-reliability.md)）。

**交付**（2026-12-26 完成；收尾审视修复后收口）：

- `model/retry.py` / `model/fallback.py` / `app/model_wiring.py`：**零事件才重试**的
  `RetryingProvider`（指数退避 + 抖动，`Retry-After` 优先且夹到 `max_delay`；默认 408 / 429 /
  全部 5xx 可重试；取消绝不重试），重试耗尽后切**显式配置**的备用模型的 `FallbackProvider`；
  每次尝试记 `ModelAttemptEvent`（带实际请求的模型名）、每次切换记 `ModelDegradedEvent`；
  `model/` 不导入 `agent` / `context`，记账靠注入回调（M5-1～M5-4）；
- `agent/budget.py` + 配置 / CLI / 会话接线：三维度预算——`max_steps` 每轮，
  `max_tokens` / `max_cost` **会话累计、从日志重算**；`[pricing]` 可配置价目表（每百万 token，
  按缓存拆分四档计价）；超限记 `BudgetExhaustedEvent` 并保留已产出文本；`max_tokens` /
  `max_cost` **单步跨线即停**（候选工具不执行、按原序配对错误结果）；连续 3 次截断熔断
  （**拍的**）（M5-5 / M5-6）；
- `agent/cleanup.py` + `app/turn.py` + 循环 `try/finally`：任何出口都补 `TurnFinishedEvent`、
  配对未完成的工具调用、清 `active_tool_calls`；资源清理登记簿挂 `on_cancel`（LIFO、异常隔离、
  可反注册）；会话关闭清空 spill 文件；SIGTERM 与二次 Ctrl-C 强制取消（M5-7）；
- 目录与宪法层（M5-8）：spill 迁回 `<state_dir>/tmp/<session_id>/`，新增
  `snapshots/<session_id>/`；会话日志目录与快照目录接入 `constitutional_extra`
  （`danger-full-access` 与规则 allow 都救不回）；`sessions/` 容器 `0o700`；
- `tools/snapshot.py` + `write_file` / `edit_file`：**写前快照**（引用唯一、单份前像上限
  64 MiB、同路径捕获链），快照失败**拒绝写入**；只有存储里确实存在快照时才记
  `SideEffectEvent.reversible=True`（M5-9）；
- `agent/undo.py` + CLI `--undo-last N` / `--undo-to <seq>` + REPL `/undo [N]`：按副作用逆序
  用前像还原，不可逆项跳过并如实报告，`--undo-to` 不静默覆盖更晚的写，**只追加**
  `UndoEvent`（及一条告诉模型磁盘内容变了的 `HarnessMessageEvent`）；离线撤销只走只读日志
  （M5-10）；
- 1594 个自动化测试（+ 2 个默认跳过的 DeepSeek 冒烟；M4 收口时 1082），`basedpyright`
  0 error / 0 warning，架构守卫 18 条全过，`loop.py` 271 行（红线 300）；
- 长期文档：原理 06、ADR-0019 / ADR-0020 定稿、ADR-0018 修订留痕、事件类型字典、调试指南、
  能力边界、设计总览、开发 / 测试指南、术语表。

**M5 复盘修复**（2026-12-26 收尾审视，每条都有回归测试）：

| 问题 | 修复 |
|---|---|
| **macOS 上大小写变体路径绕过宪法层**（高危）：APFS 默认大小写不敏感，`os.path.normcase` 在 POSIX 上却是恒等函数，把日志路径写成 `SESSIONS/<id>/EVENTS.jsonl` 就不再被认成会话目录之内 | `permission/paths.py` 在 macOS 上比较前统一 `casefold` 并做 Unicode NFC 归一化（Windows 仍用 `normcase`，Linux 保持敏感）；会话目录"不得落在工作区内"的检查走同一套比较；本机复现后补了真实 macOS 的端到端用例 |
| **快照引用会互相覆盖**：引用只由 `tool_call_id + 路径` 决定，同一 id 再写同一文件时后一次捕获覆盖前一张前像，撤销会还原出错误的字节 | 同一组合再次捕获时分配新的 ref；清单记录同路径的 `prev_ref` |
| **并行写同一文件时还原顺序错**：副作用按调用顺序记账，实际"捕获 + 替换"的顺序可能不同 | `apply_undo` 对同一路径的多个前像按**捕获链**逆序还原 |
| **`--undo-to` 静默丢改动**：还原范围内某次写的前像，会覆盖同一路径上更晚的、不在范围内的写 | 这种目标跳过并在 `skipped` 里说明（给出更晚那条的 `seq`） |
| **前像大小无上限**：用 10 个字节覆盖一个几 GB 的文件会整份复制；ADR 还误称"单文件上限 2MB" | 新增 `MAX_SNAPSHOT_BYTES`（64 MiB，**拍的**），超限拒绝快照也拒绝写入；ADR-0020 更正 |
| **"可逆"只凭工具自述**：管线不核对 `snapshot_ref` 是否真的存在 | 管线向 `SnapshotStore` 核对后才记 `reversible=True` 与 `SnapshotEvent` |
| **撤销后模型不知情**：文件已还原，模型上下文里仍是"已写入"的工具结果 | 确有还原时追加 `HarnessMessageEvent`，与活锁提示同款，不打掉前缀缓存（X 光片复验：缓存命中 94.1%） |
| **`Retry-After` 未设上限也不校验**：`3600` 会让循环睡一小时，`inf` 永远不醒 | 拒绝非有限值；`Retry-After` 同样夹到 `max_delay` |
| **"5xx 可重试"名不副实**：默认清单只有 500 / 502 / 503 / 504 | 默认清单改为 408、429 与全部 5xx |
| **尝试事件不带模型名**：备用模型的"第 1 次尝试"与主模型的无法区分 | `ModelAttemptEvent.model`（旧日志解码为空串） |
| **`nan` 能通过配置校验**：`nan < 0` 为假，随后每次退避都变成夹到的上限 | `RetryPolicy` 与 `timeout` / `retry_base_delay` 要求有限数值 |
| **成本上限缺价目表时静默无效** | 设置了 `--max-cost` 而价目表不完整时，启动即向 stderr 提示 |
| **会话目录加固**：`session.json` 的 `session_id` 未校验（可把临时 / 快照目录指到状态目录外）、`sessions/` 容器 0755、悬空符号链接抛裸的 `FileExistsError` | 元信息 ID 必须与目录一致；新建容器收紧为 `0o700`；统一抛 `SessionError` |
| **清理与回滚的边角**：spill 根目录被换成符号链接后会跟着删目标里的文件；执行期间被反注册的清理回调仍会执行；`abort_unfinished_turn` 写失败仍返回"已补写"；分叉失败的清理会删掉事先存在的孤儿目录 | 不跟随符号链接根目录；反注册后跳过；写失败如实返回 `False`；只清理本次创建的目录 |

**收口后的补充**（2026-12-26，针对上面两条遗留项）：

| 问题 | 修复 |
|---|---|
| **重启就能绕过累计上限**：`max_tokens` / `max_cost` 按会话累计，恢复会话却以本次启动的参数为准，不带参数重启一次上限就没了 | 命令行显式给过的上限记进 `session.json` 的 `budget`，恢复 / 分叉时沿用（命令行 > 会话记录 > 其余配置）；显式传入新上限则更新记录；`--list-sessions` 与 `session_restored` 事件都能看到生效的上限 |
| **撤销会覆盖用户之后的改动**：还原前像时不看文件在写入之后有没有被改过 | 写入时记下写进文件的内容指纹（`SideEffectEvent.sha256_after`），还原前比对；不一致就不动它并报告，撤销提示里也告诉模型哪些路径没有还原 |
| **撤销跳过的原因不进日志**：`UndoEvent.skipped` 只有序号，JSON 模式与事后审计都看不到"为什么跳过" | `UndoEvent.skip_reasons` 与 `skipped` 一一对应（旧日志解码为空元组） |

**必须说清的局限**：

- **真实后端没有实测**：退避参数、连续截断阈值（3 次）、前像上限（64 MiB）都是**拍的**；
  测试全部走假模型与注入的 sleep；
- **`bash` 对宪法层是黑盒**：没有路径声明时，判定只看得到命令文本，`cat` / `rm` 会话目录与
  快照目录拦不住；结构化工具的路径是参数，宪法层对它们才是硬约束。对 `bash` 的硬约束
  靠第 2 级操作系统沙箱——**M6-3/M6-4 已落地**（宪法层目录在 profile 里 deny 读与写）；
  **降级到第 1 级时这条不成立**；
- **只有 `write_file` / `edit_file` 可逆**：`bash` 写的文件、失败操作的部分副作用不在撤销范围内；
  撤销不覆盖写入之后的改动（收口后补上），但比对与还原之间仍有极短的窗口；
- **预算依赖服务端自报的 `usage`**：不返回 `usage` 的后端，`max_tokens` / `max_cost` 永远不触发；
- **降级只能换模型名**：`config.toml` / CLI 的 `fallback_models` 用同一端点与 Key，
  换端点 / Key 只有 Python 层的 `FallbackTarget` 支持；
- **大小写折叠只识别 macOS**：Linux 上挂载的大小写不敏感文件系统（如容器绑定挂载的
  macOS 目录）不在识别范围内；
- **快照目录没有自动清理**，占用随会话累计。

**它验证了吗**：用假模型 + 真实 CLI + X 光片渲染器跑过三个场景
（`python -m meteor.testing.fake_model --script … --out captures.jsonl`，再用
`python -m meteor.testing.capture` 渲染）：

- **重试 + 降级**：3 次请求——主模型 500、503，备用模型成功；
  `model_attempt = [(1, deepseek-chat, 500), (2, deepseek-chat, 503), (1, backup-model, 成功)]`，
  `model_degraded = (deepseek-chat → backup-model, attempts=2)`；
- **预算超限**：`--max-tokens 100`，这一步用量 110 → `budget_exhausted(max_tokens, 110/100)`，
  工具没有执行，`finish_reason = max_tokens`；
- **撤销后恢复**：写入把文件改坏 → `--undo-last 1` 还原为原始内容 → 恢复会话的请求里，
  前面的消息全部是"旧（前缀）"，追加了一条 `[harness]` 撤销提示，缓存命中 94.1%
  （只追加、不打掉前缀）。

### M6 · 扩展与沙箱

**做什么**：hooks、skills、MCP 支持；统一 `SandboxProvider` 接口 + 主平台（macOS Seatbelt）完整实现与逃逸测试，其他平台验证自动降级到第 1 级并明确提示（[ADR-0007](20-design/decisions/0007-sandbox-stages.md)）。

**做 skills 时注意**（来自调研）：技能库常常没用——一项覆盖 54 种设置的研究里，
只有 9 种有显著改善。三个条件必须同时满足：路由、遵循、范围。
**最有效的改进是扩大技能里的验证范围**，而不是让模型更会找技能。

**学到**：扩展点怎么设计才不会把核心搞脏（[原理 07](10-concepts/07-extension-points.md)）；
操作系统级限制怎么实现、它到底拦得住什么（[原理 08](10-concepts/08-os-sandbox.md)）。

**交付**（2026-12-26 完成；收尾审视修复后收口）：

- **第 2 级沙箱**（M6-1…M6-5）：`sandbox/{base,detect,status,policy,seatbelt}.py` +
  `app/sandbox_wiring.py`——能力探测**永不抛异常**、降级不是错误（横幅报告**实际生效**的级别
  + `SandboxDegradedEvent`）、profile 由**判定结论 + `Boundary`** 生成（工具不自报）、
  逃逸矩阵 **32 格**跑在真实 `sandbox-exec` 上；授权只对本次调用有效（`grant_paths` /
  `grant_hosts` 进本次子进程策略，不落盘）；`read-only` 档位下 `bash` 从 ask 回到 allow
  （判定器 `readonly_enforced`，兑现 ADR-0018 的推翻条件）；
- **hooks**（M6-6 / M6-7）：`hooks/base.py`——三个点（`before_request` / `permission` /
  `after_turn`）、观察型 / 闸门型、**只有拒绝能力**、失效即拒绝；钩子跑在守护线程里
  （纯 CPU 死循环的超时才生效）；`config.toml` 的 `[[hooks]]` + `--list-hooks` + 横幅可见；
  配置文件与**入口模块**都必须在工作区之外（拒绝发生在导入之前）；
- **skills**（M6-8 / M6-9）：`skills/loading.py` + `tools/skill.py` + `app/skills_wiring.py`——
  目录必须在工作区之外、`0o700`、必须含"怎么验证做对了"；索引段（名字 + 一句话）进系统提示、
  全文按需 `load_skill`；**技能不可写**（判定器 `readonly_roots`：边界内可读、写一律 deny）；
  2×2 实验（加载形态 × 验证范围）定稿了 Q10 / Q11；
- **MCP**（M6-10…M6-12）：`mcp/{jsonrpc,errors,stdio,client,tools}.py` +
  `app/mcp_wiring.py` + `testing/fake_mcp.py`——**只做 stdio、只做 tools**，协议版本
  `2026-07-28`（无状态：先 `server/discover`，每个请求带 `_meta`）；工具命名空间化
  `mcp__<server>__<tool>`、**默认 opaque**（判定只能 ask / deny，映射 `path_args` 才免批）、
  走**同一条管道**零特殊分支；服务器子进程与 `bash` 同类（`child_env` 收窄 + 沙箱包装）；
- 2109 个自动化测试（+ 3 个默认跳过的用例），`basedpyright` 0 error / 0 warning，
  架构守卫 28 条全过，`loop.py` 287 行（红线 300）；
- 长期文档：原理 07 / 08 定稿、ADR-0021 / 0022 定稿、ADR-0006 / 0007 / 0018 修订留痕、
  事件类型字典、**配置项参考（新增）**、调试指南（沙箱 / 钩子 / 技能 / MCP 各一节）、
  能力边界、设计总览（含三张 SVG）、开发 / 测试指南、术语表。

**M6 复盘修复**（各步自查轮 + M6-13 收尾审视；每条都有回归测试，位置见右列）：

| 问题 | 修复 | 回归测试 |
|---|---|---|
| **"deny 必须写在 allow 之后"是错的**（M6-1 没测过顺序就写进了实现与文档） | 实测两种顺序都拦得住；改成"防御性默认"并补两条用例 | `test_m6_sandbox_escape.py::TestProfileSemantics`、`test_m6_seatbelt_profile.py` |
| **TOCTOU 只翻转了一半**：以为沙箱关掉了这个窗口 | 拆成两条：进程内原语**仍开着**、子进程**关掉了** | `test_fault_injection_matrix.py`（两条） |
| **`localhost` 比"回环"宽**：批它放行的是本机所有网卡 | `_LOOPBACK` → `_LOCAL_HOSTS`，docstring 与测试改正 | `test_m6_grants_sandbox.py`（3 格） |
| **只读档位下以为 `.git` 管不住**（M6-0 的假设） | 实测可写根为空、`git add` 被 OS 拒；改正 ADR-0022 与风险表 | `test_m6_grants_sandbox.py` |
| **钩子写错 `point` / `kind` 会静默失效**（永不触发 / 被当成观察型） | 注册时校验并报错 | `test_m6_hooks.py`（2 格） |
| **取消收敛出来的 `RunResult` 不如实**（把累计步数当本轮、编空用量） | 从日志还原 `turn_id` / 步数 / 用量 | `test_m6_hooks_faults.py` |
| **每钩子 `timeout` 只测了显示、没测生效** | 补端到端用例 | `test_m6_hooks_loading.py` |
| **装载后目录被换成符号链接 / 权限放宽没人拦**（只有实现没有断言） | 每次 `load_skill` 重新校验 + 两条用例 | `test_m6_skills.py` |
| **`load_skill` 名字匹配不精确**（macOS 上 `WRITING-TESTS` 会打开 `writing-tests.md`，事件记错大小写、元信息头对不上） | 按目录真实条目名精确匹配 | `test_m6_skills.py` |
| **实验四格共用一个技能文件**（后一格覆盖前一格） | 按格隔离目录 | `test_m6_skills_experiment.py` |
| **`roundtrip_check` 不传剧本时与自己比**（恒真检查） | 改成逐条与抓包比对 | `test_m6_fake_mcp.py` |
| **`script_exhausted` 被当成剧本一步导出** | 导出时跳过 | `test_m6_fake_mcp.py` |
| **opaque 工具凭"没申请越界资源"就放行**（MCP 默认 opaque 会因此被自动放行） | 只有 `action="exec"`（bash，有沙箱包住）能这样放行，其余 opaque 一律 ask | `test_pipeline_fail_closed.py`、`test_m6_sandbox_bash.py`、`test_m6_mcp_tools.py` |
| **【M6-13】`wire_mcp` 装载期失败泄漏服务器子进程**：只在全部走完才挂 `agent.mcp`，某台注册抛错时已启动的没人关，`finally` 因 `agent.mcp is None` 变空操作 | 先挂运行时再逐台启动 + 异常路径 `aclose()` | `test_m6_review_fixes.py::TestMcpServerLeakOnLoadFailure` |
| **【M6-13】`--json` 模式下接线期警告写进 JSONL**（MCP 连不上时一行 rich 文本破坏事件流） | 诊断信息在 JSON 模式一律走 stderr | `test_m6_review_fixes.py::TestJsonModeKeepsStdoutPure` |
| **【M6-13】REPL `/fork` 的 MCP 语义没写进代码**（`forked.agent.mcp` 恒为 `None`，会误导） | 显式共享父分支运行时（共享、不拥有）+ 注释 | `test_m6_review_fixes.py::TestReplForkSharesMcpRuntime` |
| **【M6-13】校验器白名单与实现可能漂移**（列了不读 = 告诉模型约束有效而实际不校验） | 拆成 `VALIDATION_KEYWORDS` / `ANNOTATION_KEYWORDS` + AST 元测试 | `test_m6_review_fixes.py::TestValidatorKeywordWhitelist` |
| **【M6-13】架构守卫条数会静默漂移**（文档写 18 实际 23 过） | 元测试比对 `development.md` 与实际条数 | `test_m6_review_fixes.py::TestGuardCountMatchesDocs` |
| **【M6-13】钩子/MCP 矩阵缺"确定性守卫"一行** | 守卫三个不导入 time/random 的决策模块 + 注入变红的元测试 + 重放三次一致 | `test_m6_review_fixes.py::TestDeterminismGuard` |
| **【M6-13】降级矩阵缺"skip 且写明原因"一行** | 元测试：降级类不许挂 marker、每个 marker 必须带 reason | `test_m6_review_fixes.py::TestDegradedPathSkipDiscipline` |

**必须说清的局限**：

- **只有 macOS 有第 2 级**：Linux / Windows 与探测失败的 macOS 自动降级到第 1 级
  （只有收窄 + 判定）。降级路径是**注入平台标识**测的，**真实非 macOS 机器没有验证过**；
- **沙箱只包 subprocess**：harness 自己的进程不在沙箱里，`read_file` / `write_file` 这类
  进程内原语的 TOCTOU 窗口**依然开着**；它不防内核漏洞，也不防"被允许的资源"本身；
  第 2 级**不限制读范围**（只对宪法层目录显式 deny）；
- **第 1 级下 MCP 服务器子进程以你的身份运行**（读得到 `~/.ssh`）——与 `bash` 同类，
  有用例如实断言；**默认 opaque 的 MCP 工具每次调用都要人点头**（映射 `path_args` 可免批）；
- **MCP 只做 stdio、只做 tools**：远程传输（Streamable HTTP）**未做**——要做需要
  第二个网络出口（`httpx` 门要扩到 `mcp/`）、授权（OAuth 2.1 同族）、TLS、`Origin` 校验与
  三个 MCP 专用请求头；resources / prompts / sampling / elicitation / roots / logging 都不做；
  **2025-11-25 及更早的 legacy 服务器连不上**（不做 dual-era 回退，如实报错）；
  服务器**中途新增的工具**不会出现在当前会话（启动时一次性 `tools/list` 固定）；
- **hooks 的副作用不在撤销范围内**（撤销只覆盖 `write_file` / `edit_file`）；钩子超时 5 秒是
  **拍的**；超时之后钩子线程仍在跑（守护线程，杀不掉）；钩子决策不进投影，恢复 / 分叉不重放；
- **skills 的效果未经真实后端验证**：路由准确率 / 遵循率 / 完成率都要真实模型，M6-9 的实验
  只验证了框架侧（索引可达、成本、验证一节进不进上下文、清扫 / 重载交互）——
  "必须写验证一节"是按调研结论采纳的，**不是实验证明有效**；
- **活锁检测不认 `load_skill`**：技能全文被清扫后反复重载不会被拦（只认 `read_file` 的结果）；
- 索引段在装配期烘进 `AgentSpec`——**会话运行中增删技能要重启**才生效，且增删一次打掉一次缓存；
- `[[hooks]]` / `[skills]` / `[[mcp]]` **只能从 TOML 读**（没有 CLI / 环境变量通道）；
  顶层配置键**没有未知字段校验**（拼错会静默走默认值）。

**它验证了吗**：用假模型 + 真实 CLI + X 光片渲染器跑过**一次三样合看**的会话
（`python -m meteor.testing.fake_model --script … --out captures.jsonl` 起假模型，
`meteor -p … --json --base-url … --config …` 跑任务，`python -m meteor.testing.capture` 渲染）：

- **钩子触发**：三个点都触发——`before_request` 3 次（一轮三步，每个模型请求一次）、
  `permission` 2 次（两次工具调用）、`after_turn` 1 次，日志里 6 条 `hook` 事件全部 `pass`；
- **技能加载**：索引进了 system 段（`可用技能…- fix-tests：修测试前先看现有测试的风格`，
  全文**不**在 system 里）；模型调 `load_skill` 后工具结果里是**全文**，`skill_loaded`
  事件记 `name=fix-tests, bytes=359, has_verification=true`；
- **MCP 工具调用**：工具表里出现 `mcp__demo__echo`（命名空间化）；映射 `path_args` 后
  判定给 `allow`（边界内零打扰），`mcp_tool_call` 事件记 `server=demo, tool=echo, ok=true`；
- **缓存**：三次请求 `prompt_tokens` 1060 → 1157 → 1226，缓存命中 0% → 91.6% → 94.4%
  ——技能索引段在稳定前缀里，没有打掉缓存；
- **逃逸矩阵**：`pdm run pytest -q tests/test_m6_sandbox_escape.py -v` 在本机（macOS
  darwin 27.3.0 arm64）**32 格全过、0 skip**——28 格跑真实 `sandbox-exec`、4 格降级路径永不 skip，
  每格都带"无沙箱时本来会成功"的反向验证；
- **降级路径**：注入平台标识 / 注入探测源 / 注入会抛异常的探测源验证过（第 1 级 + 横幅写原因 +
  `SandboxDegradedEvent` + `read-only` 仍 ask）；**真实非 macOS 机器未验证**。

### M7 · 多智能体完整

**做什么**：委派工具、子智能体生命周期、消息与 inbox、预算与取消沿树传播、
自造工具 L2、拦截第 3 级接口。**前端换 Textual TUI**：智能体树、可折叠的子智能体面板、
待批准队列、预算仪表。

**学到**：智能体作为循环的参数（[ADR-0004](20-design/decisions/0004-multi-agent-first-class.md)）；
上下文隔离的价值——**以及它的代价**：委派省父上下文，不省总量。

**额外要求**：

- **两档写隔离**：默认档（研究/文档）写 `.meteor/agents/<id>/`；工程档（改代码并自跑测试）用独立 `git worktree`（`.meteor/worktrees/<id>/`）；
  无论哪一档，父智能体都是唯一能写主工作区的角色，审查后合并
  （[ADR-0004](20-design/decisions/0004-multi-agent-first-class.md) 的"并发与写目录"）；
- **回传格式**：结果 + 关键依据 + 改动清单；
- **委派工具的描述要劝阻滥用**（[ADR-0004](20-design/decisions/0004-multi-agent-first-class.md) 的"委派的成本"）：
  短任务直接做，只有深任务或需要并行时才委派。

**交付**（2026-12-29 完成）：

- **智能体树与生命周期**（`agent/tree.py`）：派生 / 回收 / 深度上限真正生效 / 树级快照
  （`TreeSnapshot`，不改 `AgentSnapshot` 的单节点语义）/ `AgentSpawnedEvent` / `AgentFinishedEvent`；
  整棵树共用一个日志，取消走 `parent.cancel.child()`；
- **边界与预算沿树继承**（`permission/boundary.py` + `PermissionEngine.derive_child` +
  `agent/inheritance.py`）：子边界 = 父 ∩ 子（**永不更宽**，试图放宽直接拒绝）；
  树级预算以根为准、触顶取消整棵树；`budget.py` 继续只依赖 `types`；MCP 工具默认不给子；
- **委派工具与三段回传**（`agent/delegate.py`）：`delegate(spec, task)` 是**第四个核心原语**；
  回传 `result` / `evidence` / `changes` 缺一不可；工具说明书写明"什么时候不该用"；
  子 id 确定性分配（重名追加 `-2`）；子返回进父 inbox 且不重复计费；
- **inbox 与转向**（`agent/steering.py`）：`drain_steering` / `maybe_compact` 外提，
  循环只留一次调用（`loop.py` 290 行）；
- **两档写隔离**：默认档私有目录（`0o700`、清单从目录扫描、**缓存目录不进清单**）、
  工程档 git worktree（父用 `merge_worktree` 显式合并、非 Git / 零 commit 自动降级并告知、
  孤儿回收）；
- **恢复与分叉的多智能体正确性**（`agent/recovery.py`）：按血缘重建整棵句柄树并沿父链装配、
  `validate_log` 四条加强不变量、子树 `ForkPoint`、恢复出的子由父链托管 turn；
- **TUI 前端**（`app/tui/`，Textual）：事件泵（攒批、跨线程保序）、智能体树 / 可折叠子面板 /
  待批准队列 / 预算仪表四件套、斜杠命令迁入、两态 Ctrl-C、**REPL 退役**（`prompt-toolkit` 移除）；
  队列式审批器是 `ask` 协议的第三个实现，跨智能体共享一把审批锁；
- **自造工具 L2**（`agent/self_built.py`）：元工具 `register_tool`（注册期校验、**注册不执行命令**）、
  作用域沿树、每会话 20 个、连续 6 轮未调用在拥有者 turn 边界摘除；
- **拦截第 3 级接口**（`sandbox/isolation.py`）：`SandboxLevel` 加 3、provider 协议与永不抛异常的探测、
  降级链 3 → 2 → 1、横幅如实写明"尚未实装"——**不实现容器 / 微虚拟机**；
- **委派成本实验**（`testing/delegation_experiment.py`）：四格 × 三任务、可复跑，
  结论与推翻条件回写 [ADR-0023](20-design/decisions/0023-agent-tree-and-delegation.md)；
- **四张行为矩阵**（委派 17 格 / 写隔离 34 格 / 审批 26 格 / 取消 23 格，共 100 格，**每格一个独立用例**）
  写进[测试指南](30-guide/testing.md)，由 `tests/test_m7_matrices.py` 逐条核对（用例必须真实存在、
  必须指向 `test_` 函数、同一矩阵内不得两格共用一个用例——参数化别名按同一函数算）；
  收尾的两套元测试都用**反例自检**过：参数化别名、指向类、删字段表、留痕无日期、目录树删行、
  docstring 断链、区间与表格不一致——七种漂移都会变红；
- 2694 个自动化测试（+ 8 个默认跳过的用例，含真实伪终端冒烟），`basedpyright` 0 error / 0 warning，
  架构守卫 31 条全过，`loop.py` 290 行（红线 300）；
- 长期文档：原理 09 定稿、ADR-0023 / 0024 / 0025 / 0026 定稿、
  ADR-0004 / 0005 / 0007 / 0011 / 0016 / 0018 / 0019 修订留痕、事件字典（补 `worktree`）、
  配置项参考（写明 M7 没有新增键）、调试指南（委派 / L2 / TUI 三节 + 树级预算一行）、
  测试指南（四张矩阵 + 复跑实验）、设计总览（模块表 / 目录树 / 四张 SVG）、
  解耦地图（两条新接缝）、术语表（七个新词条）。

**M7 复盘修复**（各步自查轮 + 收尾审视；每条都有回归测试，位置见右列）：

| 问题 | 修复 | 回归测试 |
|---|---|---|
| **【M7-13】生产 `delegate` 路径下自造工具被冻结的 `allowed_tools` 挡在请求外**（派生时冻结名单，模型注册的工具永远用不上） | `Tool.runtime_registered` + `narrow` 不按冻结名单过滤；补真实 `spawn_inherited_child` 端到端 | `test_m7_self_built_tools_l2.py` |
| **【M7-13】命令模板引号内的占位符可注入 `$(...)`** | 注册期拒绝引号内占位符 + 反向用例 | `test_m7_self_built_tools_l2.py` |
| **【M7-13】元工具伪造 `process_spawn` 副作用**（注册本身不执行命令却记副作用） | `side_effects=False` 如实声明 | `test_m7_self_built_tools_l2.py` |
| **【M7-13】恢复 / 分叉后 wiring 不再传播；淘汰跨智能体抽走工具；摘除误删同名工具** | 注册表对象共享 + 注册时拆开树外句柄；淘汰只在拥有者 turn 边界、按对象身份移除；注册期报同名冲突 | `test_m7_self_built_tools_l2.py` |
| **【M7-13】审批 / 钩子 / 记账看不到渲染后的命令** | `Tool.command_of` 给出渲染后的命令 | `test_m7_self_built_tools_l2.py` |
| **【M7-14】`bash` 越界提示写死"macOS Seatbelt"**（第 3 级时谎报后端） | 按实际级别与后端生成 | `test_m7_isolation_level3.py` |
| **【M7-14】`require_isolation=True` 被静默忽略；要求第 3 级只拿到第 1 级时事件缺信息；`>= 2` 比较可能抛异常** | 按要求重建状态并留痕；原因同时写明两条；拿不到级别按第 1 级 | `test_m7_isolation_level3.py` |
| **【M7-10】跨线程 emit 的满批就地投递会排到已排队批次之后**（乱序） | 排进有序队列，由循环线程按序送出 | `test_m7_tui_skeleton.py::TestEventPump` |
| **【M7-10】队列式审批器可能"批准了空集"**（目标与请求无交集） | fail-closed 按拒绝收尾；跳过已取消的队头 | `test_m7_tui_skeleton.py::TestQueueApprover` |
| **【M7-10】TUI 装了 SIGINT 处理器**（Ctrl-C 是按键事件，不是信号） | 只装 SIGTERM | `test_m7_tui_skeleton.py::TestCtrlC` |
| **【M7-11】审批事件成对边界**：等锁期间被取消 / 审批器抛异常时的记账 | 等锁期间取消不记事件；异常记 `approval_resolved(approved=False, approver="error")`；等锁可协作取消 | `test_m7_tui_panels.py`、`test_approval.py::TestApprovalEvents` |
| **【M7-11】树面板"等待批准"依赖别的批次顺带刷新；预算仪表每次事件都重算；孤儿句柄显示树级上限** | 按审批事件自身的批次刷新；只在账本会变的事件重算；树级上限与判定同口径 | `test_m7_tui_panels.py` |
| **【M7-12】回车提交时机**：`enter` 绑定在冒泡之后，一次读入的多行被拼成一行（`/snapshot/exit`，`/exit` 失效） | 输入框自己拦回车逐行提交；多行粘贴保留每一行 | `test_m7_tui_commands.py`、`test_m7_tui_pty.py` |
| **【M7-12】轮次运行中 `/undo` / `/fork` 会改正在跑的状态；命令异常静默失败；切分支后旧批次画到新分支** | 运行中拒绝；错误写进通知区；`epoch` 丢弃旧分支在途批次 + 单调面板 id | `test_m7_tui_commands.py` |
| **【M7-9】恢复出的非根智能体直接续写时没有祖先 turn 打开**（违反"子 turn 嵌在父 turn 内"） | `tree.open_turn` 补 `host-…` 边界、`cleanup.close_host_turns` 逆序收尾 | `test_m7_recovery_fork.py` |
| **【M7-9】`parent=` 传入时返回的 `handles` 覆盖调用方已有的句柄表；恢复的子丢了会话预算与父的提示段；`undo_session(agent_id=非根)` 事件缺父指针** | 不覆盖、沿用、带父指针 | `test_m7_recovery_fork.py` |
| **【M7-15】把模型桩的 usage 标成"实测"**（它本身就是 `estimate_tokens` 算的） | 一律标估算；实测只留给字节数 / 条数 / 次数 | `test_m7_delegation_experiment.py` |
| **【M7-15】`isolation_ok` 在直做格恒真**（文档还写成"12 格全部成立"） | 直做格记 `None`（不适用）；文档改成"6 个委派格" | `test_m7_delegation_experiment.py` |
| **【M7-15】结论缺未命中口径；因果归因写成"父侧固定开销重复"；表格换根目录就复现不出来** | 补 `cache_creation` 口径；归因改成"子侧全部输入 − 父侧省下的输入"；表格用默认根并写进抖动源 | `test_m7_delegation_experiment.py` |
| **【M7-16】事件字典漏了 `worktree`**（M7-8 就有了） | 补总表一行 + 小节；加元测试逐个核对 `event_type` | `test_m7_review_fixes.py::TestEventDictionaryCoversEveryEventType` |
| **【M7-16】默认档 `scan_private_dir` 把子智能体跑测试留下的 `__pycache__` 算进改动清单**（工程档排除缓存目录，两档口径不一致） | `EXCLUDED_DIR_NAMES` 与工程档对齐；元测试锁住两档口径 | `test_m7_write_isolation_private.py`（含锁两档口径的元测试） |
| **【M7-16】四篇 ADR 仍标草稿 / 索引状态列漂移 / 原理 09 挂草稿注记 / 三处 ADR 引用会随 `notes/` 删除而断链** | 定稿 + 索引同步 + 去掉指向短期文档的链接 | `test_m7_review_fixes.py` |
| **【M7-16 复审】矩阵里有三格"声称的期望"与用例不符**：W28 把"放行但不建 worktree"写成"拒绝"、A17 指向只有 `isinstance` 的恒真用例、W20 的期望与断言是两件事 | 拆成 W28（`delegate` 层拒绝）+ W34（继承层不建 worktree、保持只读）；A17 改指真用例；W20 期望改成"脏 → 拒绝创建"；两条误导性用例改名 | `test_m7_matrices.py`（现在还核对"必须指向 `test_` 函数"与参数化归一化） |
| **【M7-16 复审】未命中区间写成 +51%～+99%，与 ADR 自己的表格（T2 = +101.8%）矛盾**，同一个错数被抄进五篇文档 | 统一改成 +51%～+102%（总量口径 +45%～+69%）；新增"正文区间必须等于表格各行取整后的最小 / 最大值"的元测试 | `test_m7_review_fixes.py::TestDocumentedRangesMatchTheTable` |
| **【M7-16 复审】四个守卫只核对"存在性"、不核对语义**：事件字典只查 `event_type` 名字（删掉字段表也过）、修订留痕只查 `M7-`（不带日期也过）、断链只扫 `docs/`（docstring 与根 README 漏网）、目录树只查名字在文件里出现过（删掉树里那一行也过） | 四个断言按反例加固，并用反例逐个验证会变红；顺带发现 `HarnessMessageEvent` 一节确实缺 `message` 字段表，已补 | `test_m7_review_fixes.py` |

| **【M7 结项后复审 · P0】写原语的 TOCTOU**：判定检查的是解析后的真实路径，写入却经过未解析的目录链——判定后把中间目录换成符号链接，`mkdir` / `mkstemp` 就跟着链接写出 `write_root` 与宪法层之外（第 2 级沙箱拦不住，写原语在 harness 进程里） | 逐级 `O_NOFOLLOW` 打开目录链、在 `dir_fd` 上创建 / 替换；被替换即拒绝 | `test_m7_deep_review.py::TestWritePrimitivesRefuseSwappedDirectories` |
| **【M7 结项后复审】自造工具的参数值在 heredoc / 算术展开 / 嵌套引号里仍会被 shell 再求值**（"占位符在引号外即安全"靠字符扫描推断） | 值改为预赋值变量的引用，引用由 bash 规则保证；算术展开、`let` / `eval` / `declare`、单引号内等写法注册期拒绝 | `test_m7_deep_review.py::TestArgumentValuesStayData` |
| **【M7 结项后复审】自造工具无条件绕过 `allowed_tools`**（被收窄掉 `bash` 的子智能体拿回 shell）；淘汰按整棵树计轮次，子智能体跑六轮就淘汰父正在用的工具；针对 `bash` 的规则约束不到孪生工具；已结束拥有者占着 20 个上限 | 可见性 ⇔ 能用 `bash`；按拥有者计轮次；规则按 `bash` 匹配；保留字段名拒绝；拥有者结束即回收；先记账后落地 | `test_m7_deep_review.py::TestScopeAndEviction` |
| **【M7 结项后复审】`Writer` 与 `writer` 两个 id 在 APFS 上是同一个目录**，后来者清掉前者的产物（两档都是） | id 判重按 NFC + 大小写折叠；容器里"折叠后同名"的目录拒绝覆盖 | `test_m7_deep_review.py::TestIdsAndNames` |
| **【M7 结项后复审】非 ASCII 文件名"合并成功"却没落地、worktree 随即被清理**（git 默认 C 转义路径，被当成路径名）；被 `.gitignore` 忽略的新文件静默消失 | 关闭 `core.quotePath` + NUL 分隔读清单；忽略的文件如实列出；合并前给每个文件拍写前快照，合并可撤销 | `test_m7_deep_review.py::TestWorktreeMergeIsUndoable`、`TestMergeFidelity` |
| **【M7 结项后复审】子智能体改写 worktree 的 `.git` 指针，让 harness 把意图添加写进主仓库索引**；`status.showUntrackedFiles=no` 绕过 D8；找不到 git 报成无法解决的错误 | `.git` 一律不可写 + 合并前核对指针；脏检查显式 `--untracked-files=all`；git 缺失按降级处理 | `test_m7_deep_review.py::TestGitMetadataIsProtected`、`TestMergeFidelity` |
| **【M7 结项后复审】共享审批锁在"刚交接即被强制取消"时泄漏**，之后整棵树的审批都挂起；强制取消留下僵尸请求；`meteor -p` 在审批提示上按 Ctrl-C 不退出 | 交接后取消也释放锁；收掉等待中的审批任务；读输入改守护线程 | `test_m7_deep_review.py::TestApprovalConcurrency` |
| **【M7 结项后复审】审批事件的 `tool_call_id` 为空**；"批准但一个值都没批"被当成全批；无 TTY 先建了一个空会话；前端无限保留事件 | 事件带调用 id；空集按拒绝；TTY 检查提前；事件与面板历史上限 | `test_m7_deep_review.py::TestApprovalBookkeeping`、`tests/test_m7_tui_commands.py` |
| **【M7 结项后复审】恢复出的子智能体悄悄拿回父的全部工具与预算**（派生记录没记子的规格）；伪造的 `max_depth` 原样生效；子节点的判定器为空（等于免判定） | 派生记录带白名单与预算并据此重建；深度夹在根上限内；`wire_recovered_children` 沿树补判定器 | `test_m7_deep_review.py::TestSeqAndRecovery` |
| **【M7 结项后复审】委派收尾路径抛异常会留下永不回收的子句柄**；取消正在跑的子时 `agent_finished` 排在它的收尾事件之前；迟到的转向消息可绕过 `max_steps`；导出的 `spawn_child` 不做边界收窄 | 收尾任何一步失败都先回收；结束事件等 turn 收尾后补记；inbox 待处理也计入步数判定；`spawn_child` 自己收窄 | `test_m7_deep_review.py::TestStructuralInvariants` |
| **【M7 结项后复审】日志可被伪造**：同一 `child_id` 派生两次、`agent_finished` 无派生 / 重复 / 对根；一次失败的追加留下永久的 seq 空洞；分叉会话没有分叉点之前的快照（日志说可撤销，撤销报缺失） | 加强不变量；先序列化再分配序号；分叉复制前像 | `test_m7_deep_review.py::TestLogForgries`、`TestSeqAndRecovery` |
| **【M7 结项后复审】第 3 级提供者只凭自报的 `level` 就被信任**；字符串级别让启动崩掉、浮点级别让横幅与判定分裂 | 级别规范化；提供者必须用一次真实写入证明自己隔离 | `test_m7_deep_review.py::TestLevel3ProvidersMustProveThemselves` |
| **【M7 结项后复审】测试基座**：实验的空转守卫漏判"子智能体失败"；两个模型桩把未命中算成缓存写入（与生产口径相反，成本失真）；`FakeModel` 交错请求时前缀命中恒为 0；`test_prefix_cache_is_per_agent` 名不副实；矩阵 C6 / D11 / W34 三格的期望与用例不符；sleep 守门只查一个文件且认不出 `from asyncio import sleep` | 守卫点名失败委派；桩改为 `cache_creation=0`；按会话模拟前缀；三格用例重做；守门覆盖全部 M7 测试文件 | `tests/test_m7_delegation_experiment.py`、`tests/test_fake_model.py`、`tests/test_m7_harness.py` |

**体量如实记录**（每步硬上限 1500 行；两步当时合并在一个提交里，数字按文件归属估算）：
M7-13 **超限**——`agent/self_built.py` 541 行 + `tests/test_m7_self_built_tools_l2.py` 795 行，
加上注册表 / 装配 / 恢复的接线与文档回写约 1570 行（机制、测试与对照检查的六条修复在同一步落地，
与 M6-7 / M6-12 是同一种超法）；M7-14 约 1050 行（`sandbox/isolation.py` 140 + `status.py` 扩展 116 +
测试 474 + 接线与文档），略超 700–1000 的目标区间、未超硬上限（合并提交 `726a9f8` 共 2554 行新增）。

**必须说清的局限**：

- **委派的收益依赖模型**：较新较强的模型上，多智能体常常打平或输给优化过的单智能体。
  Meteor 的立场是"提供能力 + 劝阻滥用"，不是"委派一定更好"；
- **交接税只有框架侧数字**：M7-15 的实验量到"委派把父输入 token 降 34%～56%、整棵树多付
  +45%～+68%（未命中口径 +52%～+102%）、往返 3 → 5～6 次"（**token 均为估算**：模型桩按前缀模拟
  + `estimate_tokens`，只用于比较）；**完成率 / 遵循率 / 路由准确率
  不可测**——用模型桩测"委派有没有用"是循环论证；
- **依据上限 12 条未校准**：实验里最多 8 条，从没触到上限；
- **默认档写隔离共享读视图**：子智能体可能读到父智能体正在修改的中间状态；
- **工程档基于 `HEAD`**：不含主工作区未提交的脏改动（脏时按 D8 拒绝创建）；工程档是**完整检出**——
  大仓库上每个子智能体一份磁盘与检出时间（不做复用 / 缓存）；
- **第 3 级未实装**：只留协议、探测与降级；目前没有生产入口会要求第 3 级；
- **REPL 退役后无 TTY 的出路变窄**：只剩 `-p` 与 `--json`；
- **L2 的上限 20 与"连续 6 轮"是拍的**；自造工具的效果同样未经真实后端验证；
- **恢复不重放日志没记的边界细节**：子智能体的预算、工具白名单与只读档位不在日志里，
  恢复时沿用父的；直接恢复子智能体并显式传判定器时，只有该子树有判定器；
- **树级预算只能自上而下分配 + 自下而上汇总**，不能共享一个账本；`max_steps` 不参与树级判定；
- **第 1 级下的 `bash` 仍能改 `.git`**：判定器拒绝写原语碰它、合并前核对 worktree 指针，但黑盒命令拦不住；
- **TUI 的三处小缺口**：待批准面板不标明请求来自哪个智能体；轮次运行中输入的消息被丢弃（没有接到 `steer`）；
  SIGTERM 只在轮次运行期间被接管；
- **带 `parent_id` 却没有派生记录的智能体不报**：它们的用量不进树级预算投影（`attach_child` 本来就不记派生事件）；
- **跨会话委派不做**；TMerge 式的合并重放留待后续；
- **私有目录按会话保留、异常中断的孤儿由下次会话回收**——不要在同一工作区并发跑多个会话；
- **真实非 macOS 机器未验证**（第 2 级沙箱与 TUI 都在 macOS 上验的）；
  真实伪终端冒烟默认跳过（`METEOR_PTY_SMOKE=1` 才跑）。

**它验证了吗**：用假模型 + 真实 CLI + X 光片渲染器跑过**两场真实会话**，另加一次真实伪终端 TUI：

- **委派与三段回传 + 上下文隔离**（`meteor -p … --json` 对 `python -m meteor.testing.fake_model`）：
  日志里 `agent_spawned(child_id=researcher, depth=1, max_depth=2)`；父拿到的 `delegate` 工具结果是
  完整三段（`result` / `evidence: read_file notes.md（行 1-5 / 共 5 行）` /
  `changes: .meteor/agents/researcher/summary.md`）；X 光片显示**父的第二次请求只有 4 条消息**
  （系统 + 用户 + `delegate` 调用 + 三段回传），子读到的文件正文与 `write_file` 调用**不在**父的请求里；
  父那次请求缓存命中 91.8%，子的三次请求命中 95.4%～95.8%（**这两个数字来自本节这一次手工会话**，
  抓包在 `/tmp` 下、脚本未固化；`delegation_experiment.py` 的 `--all` 是另一套会话，数字不同）；
- **两档写隔离**：默认档会话里子把产物写进 `.meteor/agents/researcher/`、主工作区未被改，
  会话关闭时私有目录按策略清理；**工程档**在真实 git 仓库里跑通——
  `worktree(created, branch=meteor/fixer, 基于 HEAD)` → 子改 `calc.py` 并自测（`bash` 退出码 0）
  → 回传带 `[工程档 worktree]` 说明与 `changes: M calc.py` → 父调 `merge_worktree` →
  `worktree(merged, files=['calc.py'])`，主工作区 `calc.py` 变成修好的版本，worktree 目录与
  `meteor/fixer` 分支都被清掉；另用真实文件核对过**默认档清单排除缓存目录**
  （私有目录里有 `calc.py` + `__pycache__/*.pyc` + `.pytest_cache/CACHEDIR.TAG`，
  `collect_private_changes` 只返回 `calc.py`）；
- **孤儿 worktree 回收**：手工造一个 `meteor/orphan` worktree 模拟异常中断，
  下一次会话启动后 `git worktree list` 只剩主工作区、分支消失、`.meteor` 容器被回收；
- **降级路径**：非 Git 工作区里申请工程档 → `worktree(degraded)` 事件 + 回传写明降级原因，
  子改写私有目录；无 TTY 时 `meteor`（不带 `-p`）退出码 2 并指向 `-p` / `--json`
  （API Key 的检查在 TTY 检查之前——没配 Key 时先报 Key，两条路都是退出码 2）；
  第 3 级如实报告「第 3 级（隔离环境）：尚未实装——本次会话没有隔离环境（检测到候选后端 docker（接口已留、尚未实装，本次会话不启用））」，
  默认会话不记降级事件；
- **API Key 配置档案**（ADR-0027，2026-12-30）：`meteor keys set default` / `use` / `list` /
  `remove` 与 TUI `/keys`（密码输入框不回显；空闲时 `/keys use` 热切换下一条消息生效；
  运行中拒绝）——存储层单测用假钥匙串后端，文件回退验证 0600 / 0644 拒绝 / 符号链接拒绝 /
  原子写；密钥不进 `repr`、通知区、错误消息与 `keys.toml` 元信息（只存指纹）；宪法层
  默认路径与 `METEOR_KEYS_PATH` 自定义路径都被判定器与沙箱拒绝；**真实 macOS 钥匙串的
  弹窗行为未在自动化测试中验证**（避免触发授权对话框），首次 `meteor keys set` 时人工确认；
- **待批准队列**（真实伪终端 TUI）：让模型写**工作区外**的 `../outside.txt` →
  屏幕上出现「待批准（F1 批准队头 / F2 拒绝队头）」→ 按 F1 → 日志里
  `approval_requested(write_file)` / `approval_resolved(approved=True, approver="tui")` 成对，
  文件真的写出来；`/exit` 退出码 0，会话日志 `validate_log` 零问题；
  `METEOR_PTY_SMOKE=1 pdm run pytest -q tests/test_m7_tui_pty.py` 5 个用例全过。

## 阶段之间的依赖

```
M0 ──→ M1 ──→ M2 ──→ M3 ──→ M4 ──→ M5 ──→ M6 ──→ M7
        │                       │
        └─────── 多智能体形状贯穿全程（循环参数化）──────┘
```

- M0 独立于其他所有阶段，最先做；
- M1 的循环形状要为多智能手预留（原则 6）；
- M3 的权限和 M4 的压缩互不依赖，顺序可以调换；
- M7 的完整多智能体依赖前面所有阶段。

## 阶段文档放哪里

每个阶段开工前写的**施工计划**属于短期文档，放在 [`notes/`](../notes/README.md)，
开头注明"生命周期：本阶段结束时删除"。阶段结束时：

1. 把仍然成立的结论**回写**到 `docs/` 下对应的长期文档；
2. 删掉 `notes/` 里的阶段文档。

长期文档因此越写越准，而不是越写越多。

## 阶段完成的判断标准

每个阶段完成时，要能回答三个问题：

1. **它能跑吗？**（有可运行的代码和测试）
2. **它讲得清吗？**（对应文档已写，且初学者能读懂）
3. **它验证了吗？**（用 M0 的抓包工具看过实际行为）

三条都满足，才算完成。
