# 调试指南

> 状态：已定稿

调试 agent 和调试普通程序最大的不同在于：**问题往往不在代码抛异常，而在"模型看到的上下文"或"事件流里的某一拍"和你以为的不一样。**

Meteor 提供两件低成本观测工具，能把整个执行过程摊平到眼前：

1. **`--json` 事件流**：看 harness 内部每一步发生了什么（含 `agent_id`、序号、耗时、token）；
2. **假模型 + X 光片**：看模型每一轮**实际收到了什么**，以及前缀缓存有没有命中。

## 一、用 `--json` 看清楚每一拍发生了什么

```bash
pdm run meteor -p "看看目录里有什么，再读一下 README.md" --json
```

stdout 每一行都是一条自描述的 JSONL 事件，常见排查顺序：

| 现象 | 看哪几类事件 |
|---|---|
| 模型答非所问或陷入循环 | `tool_call_started` + `tool_result`（检查工具是不是反复报参数错或截断） |
| 成本突然飙升 | `turn_finished` 里的 `usage.prompt_tokens` 与 `usage.cached_tokens` |
| 取消后下一轮报 400 | 检查取消前后的 `assistant_message` 和 `tool_result`——每个 `tool_call_id` 必须成对 |
| 怀疑模型端报错 | `error` 事件里的 `code`（如 `ModelHTTPError` / `ModelStreamError`）与 `message` |
| 前端渲染莫名错乱、吞字 | 检查动态文本是否拼进了未转义的方括号；`ReplRenderer` 已用 `rich.markup.escape` 处理，自写渲染器要跟进 |
| 前端事件少收到 / 顺序不对 | 检查 `EventStream.listener_errors`；监听器异常会被记下来并在原事件之后追加 `ErrorEvent` |
| 工具报"违反返回契约" | 工具的 `execute` 必须返回 `ToolResult` 对象，不能直接返回字符串或字典 |
| 操作被拒绝、不知道为什么 | 看 `permission_decision` 事件的 `verdict` / `reason` / `targets`（详见第四节） |
| 判定器好像不稳定 | `project_audit(log).errors` 不为 0 就说明判定失效过，去看 `reason` 里的异常类型 |
| 普通命令也要批准 | 默认档位不该发生。先看是不是 `read-only` 档位，或命令带了 `grant_paths`（详见第四节第 4 条） |

在 TUI 中，也可以随时输入 `/snapshot` 查看整棵树的状态快照（每个智能体的状态 / 步数 / 用量）。

## 二、用假模型 + X 光片看"模型到底收到了什么"

不用花真实 API 费用，就能把 `meteor` 完整跑在一份剧本上，并把每一轮发给模型的原始请求拍成 X 光片：

```bash
# 1. 启动假模型并落盘抓包（示例剧本可写成 JSON 文件）
pdm run python -m meteor.testing.fake_model --script script.json --out /tmp/captures.jsonl

# 2. 另开终端，让 meteor 对着假模型跑任务（回环地址自动绕过系统代理，不需要 API Key）
pdm run meteor -p "看看目录里有什么，再读一下 notes.md。" --base-url http://127.0.0.1:<端口>/v1 --json

# 3. 把抓包渲染成 X 光片
pdm run python -m meteor.testing.capture /tmp/captures.jsonl
```

在 X 光片里重点盯三件事：

1. **`[tools]` 行**：非首轮应当标 `旧（前缀）`；一旦出现 `变更（前缀缓存失效）`，说明工具说明书顺序或内容抖动了；
2. **`[messages]` 列表**：除末尾本轮追加的条目外，前面的条目应当全标 `旧（前缀）`；若中段变 `新`，说明某处违背了"只追加，不改写"；
3. **`[token]` 账本与末尾汇总**：观察 `prompt_tokens` 增长速度与缓存命中率变化。

## 二·四、查重试与降级问题

模型调用失败先看事件流里的两条记账事件：

| 现象 | 看哪几类事件 / 配置 |
|---|---|
| 一次调用变慢、像是重试了 | `model_attempt` 的 `attempt` / `delay_ms` / `error_kind` / `status_code`：第几次尝试、退避等了多久、上次失败是什么 |
| 换成了别的模型回答 | `model_degraded` 的 `from_model` / `to_model` / `reason` / `attempts`：降级目标、原因与主模型尝试次数 |
| 401/403/404 立刻失败，没有重试 | 预期行为：不在 `retry_on_status` 的状态码不重试；检查 `Config.retry_max_attempts`（默认 3，1 即关闭）。配置了备用模型时仍会**降级试一次**（备用端点可以是别的 Key / 端点） |
| 5xx 的某个码没有重试 | 预期不会发生：默认清单是 408、429 与**全部** 5xx；自定义 `RetryPolicy.retry_on_status` 只在 Python 层可配 |
| 429 没有按 `Retry-After` 等待 | 检查错误对象的 `header("Retry-After")`（大小写不敏感）；`respect_retry_after` 默认开启。服务端给的值超过 `max_delay`（默认 30 秒）时按 `max_delay` 等待；`inf` / `nan` 这类非法值按"没有这个头"处理 |
| 降级之后分不清哪次尝试是哪个模型 | 看 `model_attempt.model`：每次尝试带**实际请求**的模型名（旧日志没有这个字段，解码为空串） |
| 已流出一段文本后断流，没有重试 | 预期行为：**零事件才重试**——已产出 delta 后重试会让前端看到重复文本 |
| 取消后没有重试/降级 | 预期行为：`CancelError` / `asyncio.CancelledError` 原样透传，不消耗尝试次数 |
| 想关掉重试 | `--retry-max-attempts 1`（或 `retry_max_attempts = 1`） |
| 想启用降级 | 显式配置 `--fallback-model <name>`（可重复，按顺序尝试）或 `fallback_models = ["..."]`；未配置时不降级 |

## 二·五、查压缩与活锁问题

压缩的所有线索都在日志里——**先看事件，再猜原因**。

### 1. "为什么这条历史没进请求？"

```python
from meteor.context import read_events_readonly, swept_seqs_from

events, _ = read_events_readonly("~/.local/state/meteor/sessions/<id>/events.jsonl")
swept = swept_seqs_from(events)
```

三类事件分工明确，按序号对齐着看：

| 事件 | 回答什么 |
|---|---|
| `context_marked` | **谁被标记了、为什么**（`kind` 是四类确定性标记之一，或 `explicit` 模型显式标记；`source` 区分规则 / 模型） |
| `compaction_summary` | **清掉了什么、为什么现在扫、涉及哪些路径、保留了哪些**（`reason` 里带租金与买断的具体数字） |
| `compaction_paused` | **清扫被暂停了**（活锁命中；`until_turn` 说明暂停到第几轮） |
| `sweep_requested` | **模型请求清扫了哪些条目**（`sweep_context` 工具写入；只是请求，兑现与否看装配器判定） |

被扫的内容**仍在日志里**——压缩只是"投影时跳过"，所以永远可以回溯。

### 2. "为什么该扫的没扫？"

看 `compaction_summary` 有没有出现。没有就是账没算过来：买断费按
"被扫内容**之后**所有内容"算，中段的小条目几乎扫不动（实测：反复读同一个大文件
12 次，标记 11 条、清扫 0 次）。想确认账本：

```python
from meteor.context import project_rent
print(project_rent(log, "root").describe())
# 示例：seq=5 租金=10368 买断=10000 该扫；seq=8 租金=1200 买断=30000 不扫
```

### 3. "清扫为什么停了？"

看有没有 `compaction_paused`：活锁命中后清扫会暂停**到本轮结束**，
下一条用户消息到来即自动失效。如果暂停一直不解除，看 `until_turn`
是不是大于当前用户轮次数。

### 4. "模型为什么在反复读同一个文件？"

这是活锁的典型症状。`compaction_paused` 的 `reason` 里写着是哪个路径、
在哪次清扫之后多少轮被重读；给模型的那条提示是 `harness_message` 事件，
它**追加在历史末尾**（原则 4），所以不会打掉前缀缓存。

### 5. "模型为什么不清？"（模型自管）

上下文控制原语**默认注册**（ADR-0014 定稿：默认给能力、不给义务）。
如果传了 `create_builtin_registry(context_control=False)`，模型手里就没有
`mark_context` / `sweep_context`，它想清也清不了——**那是明确选择"不让模型管"**，
此时默认触发方式（`model_self`）等于永不压缩，要压就得改用 `lazy_sweep`。

模型调了但没生效时看三处：

| 现象 | 看哪里 |
|---|---|
| 工具返回"找不到 tool_call_id" | 模型填错了 id。它只知道自己发起调用时的 `tool_call_id`，**不知道日志 `seq`** |
| 有 `sweep_requested` 但没 `compaction_summary` | 清扫请求没兑现：暂停期间不扫，或模型点名的 id 一个都认不出 |
| 有 `context_marked`（`source="model"`）但没清扫 | `lazy_sweep` 只按账判定，模型标记不直接触发清扫；`model_self` 才会兑现模型标记 |

### 6. "缓存断点填在哪？"

```python
request = assembler.assemble(log, "root", spec, tools)
print(request.cache_breakpoints)   # 下标，指向 messages；空元组 = 没有稳定前缀
```

断点**数在投影结果上**（`messages` 的下标），不是事件 `seq`——
投影会跳事件、也会为摘要事件额外产出提示消息，按事件数会算错。
稳定 = 早于最近一条用户输入 **且** 没被清扫过。

**当前适配器不支持显式断点**（Chat Completions 协议没有这个字段，DeepSeek 只做隐式前缀缓存），
所以填了也不会改变请求体——用 X 光片确认 `[tools]` 与 `[messages]` 前缀有没有变即可。

### 7. 用 X 光片对比"压缩前后"

```python
DefaultContextAssembler(apply_compaction=False)   # 压缩前的请求
DefaultContextAssembler()                          # 压缩后的请求
```

两条投影的差就是这次清扫到底省了什么。

## 二·六、查预算超限与连续截断问题

预算触顶在日志里是一条 `budget_exhausted` 事件 + `turn_finished.finish_reason`；

| 现象 | 看哪里 / 配置 |
|---|---|
| 突然停下且 `finish_reason` 是 `max_steps` / `max_tokens` / `max_cost` / `consecutive_truncations` | `budget_exhausted` 的 `limit` / `used` / `limit_value`：哪个维度、用了多少、上限多少 |
| 成本上限不生效 | 是否配了完整 `[pricing]`（`input` / `cached` / `cache_creation` / `output`，单位每百万 token）；缺任一档 `cost_of` 返回 `None`，`max_cost` 不触发。设置了 `--max-cost` 却没有价目表时，启动会在 stderr 提示"成本上限不会生效" |
| `--resume` 之后想改上限 | 显式传入 `--max-steps` / `--max-tokens` / `--max-cost`：命令行指定优先，并会更新会话里的记录；不带参数则沿用会话记录的上限（启动时会打印"预算上限沿用会话记录：…"，JSON 模式见 `session_restored.budget_note`） |
| `--resume` 之后上限"自己变了" | 上限的优先级是 命令行 > 会话里记录的（`session.json` 的 `budget`，`--list-sessions` 最后一列）> 环境变量 / `config.toml` / 默认值；只有命令行显式给过的上限才会被记录 |
| 预算停止后 `RunResult.text` 不是空串 | 预期行为：保留本轮最后一条助手回复的正文（M5-6）；文本也仍在 `assistant_message` 事件里 |
| `max_tokens` / `max_cost` 超限那一步的工具没执行，但日志里每个 `tool_call_id` 都有结果 | 预期行为：单步跨线即停，按原序配对的错误 `tool_result`（"预算耗尽"），保持零悬空；不会真的调用工具 |
| `max_steps` 超限那一步的工具却执行了 | 预期行为：`max_steps` 是"步"的上限——超限那一步的工具会执行完，然后在下一次模型调用之前停下 |
| `max_tokens` 为什么首轮没到上限、续写却停了 | `max_tokens` 是**会话累计**（从日志 `Usage` 重算）；`max_steps` 仍是**每轮** |
| 连续截断为什么熔断 | 连续 3 次 `finish_reason="length"`（**拍的，待实测调整**）；中间任意一次成功会清零；新的一轮重新计数 |
| 整棵树一起停了 | 树级上限（`tree_max_tokens` / `tree_max_cost`）：`budget_exhausted.limit` 是树级维度时，`finish_budget_stop` 取消**根**令牌，子树级联停止；树级总量**以根为准**（子 spec 更窄的预算不会变成树级上限），`max_steps` 不参与树级判定 |
| 想调大/关闭预算 | 新会话：`--max-steps` / `--max-tokens` / `--max-cost` 或 `config.toml` 对应项（`max_tokens`/`max_cost` 缺省不启用）。已记录上限的会话：`config.toml` 改不动它，要在恢复时显式传 `--max-*`；解除上限目前只能显式给一个更大的值 |

## 二·七、查中断清理与目录问题

| 现象 | 看哪里 |
|---|---|
| 异常后日志缺 `turn_finished` / 下一轮报错 | 预期不会发生：`run_agent` 的 `finally` 会补 `turn_finished(finish_reason="error")` 并复位状态；若见到半轮，检查是不是进程被 SIGKILL |
| 取消后 `agent_cancelled.reason` 是"强制中断" | 二次 Ctrl-C（或 SIGTERM 之后的 Ctrl-C）；仍走协作路径，工具结果已配对 |
| 取消后日志里 `agent_cancelled.reason` 是"SIGTERM" | 容器/服务停止信号，协作取消 |
| 会话关闭后完整输出文件没了 | 预期行为：`SessionStartup.close()` 清空 `tmp/<session_id>/` 里的文件；中途取消不清 |
| 恢复旧会话时多了一条 warnings | 旧 `<session>/tmp` 文件已迁移到 `<state_dir>/tmp/<session_id>/`；同名冲突或子目录/符号链接会保留旧文件并警告 |
| `danger-full-access` 下读写会话日志/快照仍被拒 | 预期行为：它们通过 `constitutional_extra` 进入宪法层（`sessions/<id>/`、`snapshots/<id>/`）。macOS 上换成大小写变体的路径（`SESSIONS/<id>/…`）同样被拒：包含判定按文件系统语义做大小写折叠 |
| `bash` 里 `cat` 会话日志没有被拦 | **只在降级到第 1 级时是已知局限**：`bash` 没有路径声明时是黑盒，宪法层看不到它要碰哪个文件。第 2 级（macOS Seatbelt）下会话目录在 profile 里 deny 读与写，会被操作系统拒绝——先看启动横幅的"拦截级别" |
| 写文件报"目标文件超过写前快照上限"且目标未变 | 预期行为（M5 收尾）：被覆盖的旧文件超过 64 MiB（**拍的**）时不做前像、也拒绝写入；大文件请用 `bash`（不可逆）或先精简 |
| 完整输出读不到但截断提示里有路径 | 路径应在 `<state_dir>/tmp/<session_id>/`（M5-8 起）；旧会话恢复时才在 `<session>/tmp`（迁移后移除） |
| 纯文本回复被截断后没有结束本轮 | 预期行为：`finish_reason="length"`（即使无工具调用）不当作正常结束，继续下一步直至续写完成或连续截断熔断（3 次） |
| 写文件报"无法创建写前快照"且目标未变 | 预期行为（M5-9 快照失败拒绝写）：检查 `<state_dir>/snapshots/<session_id>/` 是否存在/可写、是否被文件占用；此时不会记 `SnapshotEvent` / `SideEffectEvent` |
| 想查一次写操作的写前前像 | `SnapshotEvent.ref` → `<state_dir>/snapshots/<session_id>/<ref>`；`manifest.jsonl` 记录 ref、路径、`existed`、`bytes_before` |
| `SideEffectEvent.reversible` 为什么是 `false` | 只有带完整有效快照（`write_file` / `edit_file` 且注入了 `SnapshotStore`）才为 `true`；`bash` 的 `process_spawn` 与无快照写/旧日志为 `false` |
| 失败/取消的写留下了快照？ | 预期不会：写入失败或取消会把刚拍的快照 `discard`（删文件与清单条目）；若见到残留，检查是否进程被 SIGKILL |

## 二·八、查撤销（undo）问题

撤销的所有线索也在日志里：`SideEffectEvent`（可逆性/`snapshot_ref`）、`SnapshotEvent`
（前像映射）与 `UndoEvent`（还原/跳过/路径/原因）。常用入口：

```bash
pdm run meteor --undo-last 1 --session <id>     # 撤销该会话最近 1 条可逆副作用
pdm run meteor --undo-to <seq> --session <id>   # 撤销 seq <= <seq> 的全部副作用
pdm run meteor --undo-last 2 --json             # 只输出一行 UndoEvent（脚本用）
```

| 现象 | 看哪里 |
|---|---|
| 撤销后文件没变 / 进了 `skipped` | 看 `UndoEvent.skipped` 与对应 `SideEffectEvent`：`process_spawn`（bash）或无快照写本就不可逆；快照文件被清理/手工删也会跳过 |
| 撤销报"快照元数据缺失/不一致" | 检查 `SideEffectEvent.snapshot_ref` 与 `SnapshotEvent.ref` 是否匹配；日志被手工改过时 `plan_undo` 会跳过而不是乱还原 |
| 撤销报"日志尾部不完整"且源文件哈希不变 | 预期行为：离线撤销只走 `read_events_readonly`，不修尾部半行；先恢复会话或修复日志再撤销 |
| 重复执行 `/undo` 或 `--undo-last` 没有效果 | 预期行为：已有 `UndoEvent` 记过的序号不再处理（幂等）；第二次只有一条"没有可撤销项"的 `UndoEvent` |
| 撤销时某项进了 `skipped`，原因写着"被改动过" | 预期行为：文件在这次写入之后被改过（或被删除、变成符号链接 / 目录），撤销不覆盖后来的改动，保持现状；确实想还原就先处理掉之后的改动，或直接手工恢复 |
| 旧会话撤销时没有这层保护 | 旧日志的 `side_effect` 事件没有 `sha256_after`，无从比对，按原来的行为直接还原 |
| `--undo-to <seq>` 时某项进了 `skipped`，原因写着"更晚写入" | 预期行为：同一路径上还有不在撤销范围内的更晚的写，还原前像会把它覆盖掉，所以跳过并说明；想一起撤销就扩大范围或用 `--undo-last N` |
| 撤销后下一条模型请求里多了一条 `[harness]` 消息 | 预期行为：撤销改了磁盘，harness 追加一条 `HarnessMessageEvent` 告诉模型哪些路径已还原；它追加在末尾，不打掉前缀缓存 |
| 同一文件写了多次，撤销后内容不对 | M5 收尾已修：同一文件的前像按快照清单的**捕获链**逆序还原（`manifest.jsonl` 的 `prev_ref`），不再受并行调用记账顺序的影响 |
| 想"回到第 N 步重新开始"对话 | 用 `--fork-at` / `ForkPoint.at_seq` + `fork_agent`（只读源日志前缀），不要改写历史 |

## 二·九、查写隔离（默认档私有目录）问题

默认档写隔离让子智能体**读工作区、只写 `.meteor/agents/<agent_id>/`**（M7-7）。
排查时先确认三件事：子智能体是不是写隔离档（`child.spec.boundary.write_root` 非 `None`）、
当前沙箱是不是第 2 级、操作是写原语还是 `bash`。

| 现象 | 看哪里 / 原因 |
|---|---|
| 子智能体写主工作区被拒，理由含"写隔离" | 预期行为：判定器 `PermissionEngine.decide()` 的写收窄（`Boundary.write_root`）——写原语 / 写 grant 落在私有目录之外一律 `deny`，规则 `allow` 与人批准都救不回来（`danger-full-access` 下也按写收窄拒） |
| 子智能体读主工作区也要批准 / 被拒 | 不应发生：读范围仍是工作区（在 `_inside_roots()` 里，边界内零打扰）；检查 `PermissionEngine.boundary.write_root` 是否被错误地设成了别的目录 |
| 子智能体 `bash` 每条命令都问人 | 没有生效的第 2 级沙箱时，写隔离下的 `bash`  intentionally 退回逐条 `ask`（`bash` 是黑盒，判定无法确认它不会写主工作区；降级不能放宽判定）。先看横幅的"拦截级别"：第 2 级生效时应由 Seatbelt 强制，不再逐条问 |
| 子智能体 `bash` 能写主工作区 | **第 1 级才可能**：没有操作系统沙箱时 `bash` 仍是黑盒，逐条 `ask` 只能靠人判断；第 2 级下 `policy_for` 的可写根只含私有目录 + 用户临时根（工作区在临时根内时不加临时根），`echo bad > main.txt` 会被 Seatbelt 拒（输出里带"写隔离"提示） |
| `changes` 里没有某文件 | 默认档的 `changes` 从**私有目录扫描**得出（相对工作区路径，如 `.meteor/agents/<id>/out.txt`），不看事件也不看模型自报；文件必须真的落在该子智能体的私有目录里。嵌套委派会汇总子树各目录 |
| `changes` 里有上一轮的残留文件 | 不应发生：派生前 `prepare_private_dir` 会清掉同名目录（异常中断的残留）；若见到，检查子 id 是否被复用或目录被手工创建 |
| 私有目录权限不对 / 容器被拒绝 | 目录（与新建容器）应为 `0o700`；`prepare_private_dir` 拒绝 `agent_id` 含路径分隔符 / `..`，也拒绝 `.meteor` / `.meteor/agents` 是符号链接或文件（防写隔离目录指到工作区外） |
| 会话关闭后 `.meteor/agents/<id>/` 还在 | 预期不会：`SessionStartup.close()` 调 `cleanup_private_dirs` 删除本会话登记的目录并回收容器内孤儿目录、空的 `.meteor/agents` / `.meteor`；若进程被 SIGKILL，下次会话关闭 / 下次同名派生会清掉残留 |
| 会话里想读回子智能体产物 | 目录在会话内**保留**（按会话保留策略），父可用 `read_file` 读 `.meteor/agents/<id>/…` 再自己写回主工作区（父是唯一能写主工作区的角色）；会话关闭时清理 |
| 撤销子智能体私有目录里的写入 | 与普通写入相同：子句柄共用根会话的 `SnapshotStore`，`SnapshotEvent` / `SideEffectEvent` 按实际私有目录路径记账，子智能体自己的 `undo()` 可还原；根撤销不动子文件、子撤销不动根文件（D18） |
| 私有目录写前快照报错 | 与其他写入相同：检查 `<state_dir>/snapshots/<session_id>/` 可写、目标不超过 64 MiB；快照失败时拒绝写并给出可读错误 |

## 二·十、查写隔离（工程档 git worktree）问题

工程档（M7-8）让子智能体在 `.meteor/worktrees/<agent_id>/` 里独立改代码并自跑测试；
父智能体审查后用 `merge_worktree` 显式合并。排查时先看 `WorktreeEvent`、`merge_worktree`
工具结果与 `git worktree list`。

| 现象 | 看哪里 / 原因 |
|---|---|
| 委派被拒：`主工作区有未提交改动（D8）` | 预期行为：子 worktree 只看得到 `HEAD`（看不到未提交 / 未跟踪 / 被忽略文件，W4），所以拒绝创建、不自动 stash。先 `git add`/`git commit` 或 `git stash`（由用户决定）再委派 |
| 委派返回 `[写隔离降级]` / `metadata.degraded_from=="git-worktree"` | 工作区不是 Git 仓库或零 commit（`HEAD` 不存在）——工程档不可用，自动降级为默认档私有目录并明确告知父智能体（不是静默）；日志里有 `WorktreeEvent(action="degraded")` |
| `git status` 出现 `?? .meteor/` | `.meteor/` 没被忽略。`create_worktree` 会在 `.gitignore` 未忽略时补本仓库 `.git/info/exclude`；若仍出现，检查 `.gitignore` / `info/exclude` 被改或权限不可写 |
| 禁止在主工作区跑 `git clean -ffdx` | `-fdx` 会跳过嵌套 worktree、`-ffdx` 会直接删掉（W3）；`.meteor/` 进忽略不代表安全 |
| 子智能体 `bash` 的自测命令每条都问人 | 与默认档相同：没有生效的第 2 级沙箱时写隔离下的 `bash` 退回逐条 ask（第 1 级无法拦住黑盒命令，降级不能放宽判定） |
| 子智能体 `git add` / `commit` 失败或报错 | 预期：子智能体**不得提交**（worktree 里的 git 写操作会写主仓库 `.git`，W8）；它只改文件，由父用 `add -N` + `diff --binary` + `apply` 合并。系统提示已写明"不要 git commit"；`merge_worktree` 检测到子提交（HEAD 不是主 HEAD 祖先）会拒绝合并 |
| `merge_worktree` 返回冲突 / `主工作区未被改动` | 预期：`git apply` 是原子的（一条失败整批不落地，W10）；冲突时主工作区保持原样、worktree 保留。父检查冲突后重试，或 `action="discard"` 放弃。冲突后不要手工拷贝覆盖主工作区 |
| 合并后主工作区出现 `.pytest_cache` / `__pycache__` | 不应发生：改动清单与补丁都排除缓存目录（`EXCLUDED_DIRS`）；若出现，检查子智能体是否改了被跟踪的缓存文件或清单过滤被绕过 |
| 合并后二进制文件损坏 / 缺失 | 合并必须带 `--binary`（W10：不带会丢二进制且整批失败）；若手工合并请用 `git diff --binary` |
| 合并后 worktree / 分支还在 | 合并成功会 `remove --force` → `prune` → `branch -D` 清理；冲突 / 失败时**预期保留**供检查；清理失败看 `WorktreeEvent(reason)` 里的错误 |
| 想放弃工程档产物 | 父智能体调 `merge_worktree(child_id="…", action="discard")`（不合并、直接 `unlock` → `prune` → `branch -D`）；不要用裸 `rm -rf` 删 worktree（会留下 `.git/worktrees` 元数据 / 分支） |
| 会话关闭 / 启动后 `.meteor/worktrees/` 还在 | 预期不会：`SessionStartup.close()` 调 `cleanup_worktrees`，新建 / 恢复 / 分叉启动时调 `recover_orphan_worktrees`（`unlock` → `prune` → `branch -D` + 空容器回收）；若进程被 SIGKILL，下次启动 / 下一次创建前会清掉孤儿。容器被符号链接占用时拒绝清理并报告错误 |
| 父智能体异常退出后留下孤儿 worktree | 父取消 / 错误结束会经 `discard_subtree` → `finish_child(discard_worktree=True)` 丢弃；即使进程崩溃来不及跑，启动恢复也会回收（有专门用例） |
| `merge_worktree` 报"不是由你派生" | 显式合并只能由派生该子智能体的**直接父智能体**执行（`_spawner_for` 校验父子关系）；孙子的合并由中间父做，或由中间父把结果交回上层 |
| 父的 `spec.boundary.workspace` 收窄到子目录时，再派工程档被拒 | 预期：worktree 在根工作区 `.meteor/worktrees/` 下，若不在父边界工作区内，收窄器拒绝且不留 worktree（`InheritanceError`） |
| 嵌套工程档（工程档子再派工程档） | 子边界是它的 worktree，worktree 路径又落在根工作区容器内——收窄器会以"不在父边界工作区内"拒绝；嵌套改码应由父层委派或让中间子只做默认档工作 |
| 工程档被拒：`工作区不是 Git 仓库的根目录` | 预期降级：工作区只是仓库的子目录时 worktree 会检出**整个仓库**（含工作区之外的文件），所以不创建 worktree、自动降级为默认档并告知父智能体（`WorktreeEvent(degraded)`）。要让工程档可用，请把工作区设为仓库根目录 |
| 工程档被拒：`不能作为 git 分支名` | 子智能体名含 `:` / 空格 / `~` / `..` 等不能出现在分支名里的字符（分支是 `meteor/<agent_id>`）；给子智能体换一个只含字母、数字、连字符、下划线或点的名字 |
| 工程档被拒：`子智能体的写目录 … 不在父写目录的私有容器之内`（嵌套委派） | 预期行为：工程档子智能体的边界是它的 worktree，默认档孙子的私有目录在根工作区 `.meteor/agents/` 下、落在它之外——收窄器拒绝。工程档子智能体只能再派**只读**孙智能体；要嵌套改码请由上层分别委派 |
| 先派默认档再派工程档，被 D8 以 `?? .meteor/` 拒绝 | 已修：`.meteor/` 是 harness 自己的目录，脏工作区检查会排除它；只有用户自己的未提交 / 未跟踪改动才按 D8 拒绝 |
| 合并后子智能体 `undo()` 没有回滚主工作区 | 预期：子的写前快照记的是 worktree 里的实际路径，合并并清理 worktree 后再撤销只会把文件还原到一个已回收的目录（会话关闭时清掉）；要回滚合并，由父对自己工作区里的改动做撤销 |
| 父进程崩溃后未合并的 worktree 不见了 | 预期：会话启动时的孤儿回收没有宽限期（`unlock` → `prune` → `branch -D`），崩溃后尚未合并的工作会丢；要保留就在父还在时显式 `merge_worktree`（这是已知取舍，见 ADR-0024 局限） |
| `merge_worktree` 返回 `当前档位为 read-only` | 预期：合并会改写主工作区，只读档位下即使工具声明为 `read` 也会被显式拒绝 |

## 三、查会话恢复与分叉的问题

会话状态全部来自落盘日志，所以"恢复后行为不对"几乎总能归结为**日志里的某一拍**
和预期不一样。先看日志，再看报告。

### 1. 先跑校验：日志有没有病

```python
from meteor.context import validate_log, read_events_readonly

events, warnings = read_events_readonly("~/.local/state/meteor/sessions/<id>/events.jsonl")
for problem in validate_log(events):
    print(problem)
```

`validate_log()` **只报告不抛异常**，一次报全八类问题：`seq` 断号、
悬空 `tool_call_id`、缺 `TurnFinishedEvent`（崩溃留下的半轮）、血缘不自洽，
以及多智能体的四条加强不变量（M7-9）：非根智能体缺 `parent_id` / 出现多个根、
血缘成环、深度超过 `max_depth`、子 turn 没有嵌在父 turn 内或交叉收尾。
健康日志返回空列表；单智能体的旧日志没有子智能体，后四条对它无事可查。

`warnings` 里是打开日志时遇到的事（尾部半行被丢弃等）——半行是崩溃的正常产物，
不算损坏；要"一条都不能少"就传 `allow_truncated_tail=False` 拒绝恢复。

### 2. 看恢复/分叉自己说了什么

`--json` 模式下恢复或分叉会**先输出一条 `session_restored` 事件**：

```bash
pdm run meteor -p "继续" --json --resume | head -1
```

里面有 `kind`（`restored` / `forked`）、`session_id`、`restored_events`、
`fork_point`、`base_session_id`，以及 `warnings` / `problems`。
脚本据此知道自己在哪条分支上；排查时先确认这四项符合预期。
`budget` 是本次生效的预算（含沿用会话记录的部分），`budget_note` 用一句话说明上限从哪来
（沿用会话记录 / 本次指定并更新 / 沿用源会话的记录）。

另外注意：`-p/--prompt` 每次只跑**一轮**（自动落盘成会话）；需要多轮对话时，用 `--resume` 跨进程续写，或在交互式 TUI 里连续输入。

### 3. 分叉后行为不对

- 分叉点是**该用户消息之前**（`--fork-at N`），所以新会话不含第 N 次提问；
- 截断在 turn 中间的分叉点会被**直接拒绝**（`ForkError`），不会留下半轮——
  错误信息会提示改用 turn 边界；
- 原日志一字不动：分叉只读源日志（`read_events_readonly`），
  连尾部半行都不会顺手修掉。需要核对时比对文件哈希；
- 多智能体会话里 `--fork-at N` 的 N **只数根智能体的用户消息**（子智能体的"用户消息"是
  `delegate` 写入的任务提示）；`ForkPoint.before_user_message(N, agent_id=...)` 可按某个
  子智能体自己的消息定位，但这种切点通常落在父 turn 内，会被拒绝并提示改用 turn 边界；
- 分叉复制的是**整棵树**的前缀：新分支里子智能体的事件原样保留、`parent_id` 与原分支
  一致；`fork_agent` 返回的 `handles` 是重建出的整棵句柄树。

### 3b. 恢复出来的子智能体没有判定或钩子

`restore_agent(info, agent_id=...)` 不传装配参数时，恢复出的句柄没有判定器 / 钩子
（与 M7-9 之前的行为一致）。要让它照常受判定与钩子约束：传 `engine=`（目标自己的判定器，
它的后代从它逐级 `derive_child` 收窄）与 `hooks=` / `approver=` / `sandbox=` / `mcp=`，
或传 `parent=` 接到现存的父句柄上继承（日志里的父智能体必须与它一致，否则 `RecoveryError`）。
`resume_session` / `fork_session` 接受同一组参数。日志里已结束的子智能体只接血缘指针、
不会挂回根的 `children`，所以根取消时不会被重复回收。

### 4. 会话列表与元信息

```bash
pdm run meteor --list-sessions     # 制表符分隔、按时间倒序，可直接 cut/awk；最后一列是会话记录的预算上限
```

`session.json` 缺失或损坏的会话目录会被 `list_sessions()` **跳过**
（那是创建中途崩溃的产物），不是报错——目录留着等人工判断。

## 四、查权限问题

权限问题有三类，各有各的查法：

### 1. "为什么这个操作被拒绝了？"

看 `permission_decision` 事件（`--json` 模式每条都有）：

```bash
pdm run meteor -p "读一下 /etc/hosts" --json | grep permission_decision
```

重点看三个字段：

| 字段 | 含义 |
|---|---|
| `verdict` | `allow` / `deny` / `ask` / `error`。**`error` 表示判定自己失效了**（抛异常、超时、返回垃圾），不是"不允许" |
| `reason` | 人可读的理由，写明了是哪条规则、哪个宪法层目标 |
| `targets` | 被判定（与被批准）的**具体值**——规范化后的绝对路径，不是原始参数 |

`verdict="error"` 不为 0 就该去查判定器：它的 `reason` 里带着异常类型与消息。

### 2. "判定器是不是坏了？"

用审计投影一次看全四项（只看"拦了多少"会误导）：

```python
from meteor.context import project_audit

summary = project_audit(agent.log)
print(summary.describe())
# 判定调用 5 次（allow=2、ask=1、deny=1、error=1）；会话完成：是；实际副作用：file_write=1
```

四项要一起看：

- **判定调用次数 + 各结论计数**：`error` 多说明判定器不稳定，不是模型在乱试；
- **会话是否完成**：拦了很多但会话没完成，这不是"安全"，是"坏了"；
- **是否有实际副作用**：批准了但没有副作用事件，说明操作其实没执行。

### 3. "规则为什么没生效？"

三条最常见的坑：

| 现象 | 原因 |
|---|---|
| 写了 `verdict = "ask"` 报错 | 规则只接受 `allow` / `deny`。越界**默认**就是 ask，无需配置 |
| 规则文件被拒绝加载 | 规则文件落在**工作区之内**——它是宪法层，必须放在 `~/.config/meteor/` 下 |
| 配了 allow 但还是问人 | 检查 `prefix` 是不是绝对路径；相对路径不会被接受 |

规则文件坏了**不会阻止启动**（宪法层与默认边界仍然生效），但启动时会打印
`权限配置错误：权限规则未加载……`——**不要忽略这行**，它意味着你写的规则全都没生效。

### 4. "为什么普通 `ls` 也要我批准？"

**默认档位（`workspace-write`）下，不申请任何越界资源的命令不该问人。**
如果你看到普通命令被要求批准，先查三件事：

| 现象 | 原因 | 怎么确认 |
|---|---|---|
| 当前档位是 `read-only` **且横幅显示第 1 级** | 只读档位下**每条**命令都要人判断它是否真的只读（第 1 级拦不住 `rm`）。第 2 级生效时横幅会写"只读由操作系统沙箱强制，bash 不再逐条询问"（M6-5），此时不该再问人 | 看启动横幅的"拦截级别"与"当前档位"，或 `--permission-mode` |
| 命令带了 `grant_paths` / `grant_hosts` | 申请了越界的具体值，批准的是那些值 | 看 `permission_decision` 事件的 `targets` |
| 两者都不是 | 判定器行为异常——这是个 bug，请报出来 | `verdict` 与 `reason` 一起看 |

判定事件里 `verdict="allow"` 且 `reason` 含"命令在边界内执行"就是正常放行。

### 5. 确认审计事件没有污染上下文

判定事件与副作用事件是**审计数据**，不该进模型请求。用 X 光片确认：

```bash
pdm run python -m meteor.testing.capture /tmp/captures.jsonl
```

在 `[messages]` 列表里不应该出现任何 `permission_decision` / `side_effect` 的内容。

## 四·四、查沙箱问题

拦截级别是**实际生效**的级别，不是探测结果（M6-2 起横幅报告的就是它）。

### 1. "现在是第几级？"

看启动横幅的"拦截级别"那一行，三种文案对应三种事实：

| 横幅 | 事实 |
|---|---|
| 第 3 级（隔离环境生效） | 有第 3 级提供者接上（**本阶段没有实装**，只在注入提供者时出现） |
| 第 2 级（操作系统沙箱生效） | Seatbelt 已接上，`bash` 子进程被操作系统限制 |
| 第 1 级——没有操作系统沙箱：`<原因>` | 降级（探测失败 / 非 macOS / 无 `sandbox-exec`）；日志里另有一条 `sandbox_degraded` 事件记原因 |
| 第 1 级——沙箱未接线 | 装配处没调 `wire_sandbox`（只有内存入口或测试会这样） |

横幅另有一行**第 3 级（隔离环境）**：级别不到 3 时它一定写"尚未实装——本次会话没有
隔离环境"，并附上探测原因（检测到 docker / podman 之类的候选后端会点名，但不启用）。
默认会话不要求隔离环境，所以**第 3 级未实装不会记 `sandbox_degraded` 事件**；
只有显式要求（`wire_sandbox(..., require_isolation=True)`）而拿不到时才记。

### 2. "命令失败了，是被沙箱拦的还是命令本身不行？"

`bash` 的沙箱拒绝提示会说明是操作系统拒绝，并给出申请通道（`grant_paths` / `grant_hosts`）——
**只读档位下不说"可以申请"**（申请了也没用）。判断"真的被拦住"要带反向验证：
同一条命令**不加沙箱**时本来会成功（`tests/test_m6_sandbox_bash.py` 每格都这么做），
否则"被拒"可能只是文件不存在、权限不够或命令写错了。

### 3. 第 1 级的已知局限（别把它当 bug 查）

没有操作系统沙箱时，`bash` 子进程仍以你的身份运行：能读 `~/.ssh`，也能写工作区之外的东西
（包括技能目录——见下一节）。这与"收窄防不住子进程用已有权限做事"是同一件事，
横幅已经如实说明。第 2 级下宪法层目录（会话日志、快照）在 profile 里 deny 读与写。

## 四·五、查 hooks 问题

钩子有两种失败，**语义不同**（ADR-0021）：装载期失败 = 报错退出（退出码 2、点名是哪个钩子）；
运行期失败 = 失效即拒绝（闸门型）或只记日志（观察型），会话继续。

### 1. "我的钩子装上了吗？"

```bash
meteor --list-hooks            # 纯文本：名字、挂在哪个点、观察型还是闸门型、超时、入口
```

启动横幅也会打同一份事实（没有钩子时如实说一句"无"）。
**看不见的钩子会悄悄改变行为**——先确认它在不在，再谈它做了什么。

### 2. 装载就失败（退出码 2）

| 报错里的关键词 | 原因 |
|---|---|
| `不是合法的 Python 入口` / `不接受 shell 命令入口` | 入口必须是 `包.模块:属性`；**不做子进程钩子**（ADR-0006 / D7） |
| `不可导入` | 模块找不到、属性名写错，或模块自己导入时抛了异常（原始异常写在消息里） |
| `位于工作区 … 之内` | 配置文件或**入口模块**落在工作区内——两条都是硬约束（模型能写的地方不能放钩子） |
| `在 … 上重复声明` | 同一个点上名字必须唯一 |
| `是闸门型，却挂在 after_turn 上` | 那个点上没有可拒绝的操作，闸门型注册进去只会"看起来在保护" |
| `point=… 未知` / `kind=… 非法` | 名字写对了、点或类型写错了：**写错点名的钩子永远不会触发**，写错 `kind` 会被静默当成观察型——所以注册时就报错（程序内 `HookRegistry.register` 与配置解析都查） |

### 3. 运行期：这次操作为什么被钩子拒绝了？

工具结果里会写明 `操作被钩子拒绝（仅本次）：<原因>`；日志里对应一条 `HookEvent`：

```python
[e for e in agent.log.all_events() if isinstance(e, HookEvent)]
```

看 `outcome` / `error` / `duration_ms` 三个字段：

| `outcome` | 含义 |
|---|---|
| `pass` | 放行（观察型若返回了 `deny_reason`，会在这里写明"无拒绝能力、已忽略"） |
| `deny` | 闸门型拒绝——要么是钩子自己的理由（看 `reason`），要么是**失效**（看 `error`：异常 / 超时 / 返回了非 `HookOutcome`） |
| `error` | 观察型失效，只记日志，不影响执行 |

`duration_ms` 明显接近超时值就是超时。**超时的钩子线程仍在跑**（守护线程，杀不掉）——
它不会阻塞会话，但会占着 CPU 直到自己收工。

### 4. 钩子没有按预期触发

- `before_request` 是**每个模型请求**一次，不是一轮一次（一轮多步会触发多次）；
- `permission` 是每次工具调用一次；**判定已经拒绝的操作不会走到钩子**——
  闸门型只能把 allow 收紧成 deny，救不回被判定或被人拒绝的操作；
- 恢复 / 分叉**不重放**历史钩子：历史里钩子做过什么只能从日志事件看。

## 四·六、查技能问题

技能是**说明书数据**（M6-8）：目录必须在工作区之外、权限 `0o700`、
必须含"怎么验证做对了"一节；系统提示里只放"名字 + 一句话"的索引，全文用 `load_skill` 读。

### 1. "技能装上了吗？索引进请求了吗？"

启动横幅会打出技能目录与已装载的技能（没有技能时如实说出目录在哪）。
要确认索引**真的进了请求**，用 X 光片看那条 system 消息：

```bash
pdm run python -m meteor.testing.capture /tmp/captures.jsonl
```

索引段在 system 消息的**末尾**（前面几段不动，增删技能只让缓存失效一次）。

### 2. 装载就失败（退出码 2）

| 报错里的关键词 | 原因 |
|---|---|
| `缺少“## 怎么验证做对了”一节` / `一节是空的` | 技能必须说清怎么验证做对了（必填，且不能只有标题） |
| `缺少元信息头` / `没有闭合` | 文件要以 `---` 开头、里面至少一行 `summary: 一句话`，并用第二行 `---` 收尾 |
| `缺少 summary` | 索引靠这一句话路由，缺了模型不知道何时该加载它 |
| `与文件名 … 不一致` | 元信息头的 `name` 必须与文件名相同（索引与 `load_skill` 都按文件名认技能） |
| `出现未知字段` | 元信息头只认 `name` / `summary` |
| `位于工作区 … 之内` | 技能目录必须在工作区之外（模型能写的地方不能放技能） |
| `权限是 0755，应为 0700` | 目录权限过宽；按报错里的 `chmod 700 <目录>` 修（装载不会悄悄改你的权限位） |
| `只差大小写` | 两个技能名只差大小写（macOS 上是同一个文件），索引会认错 |

### 3. 模型说"没有这个技能" / 名字非法

`load_skill` 的错误是可读的：没有该技能时会列出可用技能名；名字带路径分隔符、
`..` 或以 `.` 开头会被直接拒绝（名字到路径的收敛由工具自己做，模型给的名字出不了技能目录）。

### 4. "为什么模型写不了技能？"

这是**设计如此**，三层拦：工具名收敛 → 判定器的**只读根**（写与"申请授权去写"一律 deny，
所有档位下都拦）→ 沙箱（技能目录不是可写根）。

**第三层只在第 2 级生效**：没有操作系统沙箱时 `bash` 的自由文本命令判定不了，
写技能目录拦不住——与"`bash` 能读 `~/.ssh`"同一类，横幅第 1 级那一行已经说明。

### 5. 技能改了没生效

索引段在**装配期**烘进 `AgentSpec`：会话运行中增删技能要重启才生效。
改了某份技能的正文则不必重启——`load_skill` 每次都从磁盘重读（并重新校验格式）。

## 四·七、查 MCP 问题

MCP 服务器是**按 `config.toml` 的 `[[mcp]]` 启动的本地子进程**（只做 stdio、只做 tools）。
工具名形如 `mcp__<server>__<tool>`，与其他工具走同一条管道。

### 1. "MCP 服务器连上了吗？"

**连不上不是致命错误**，会话照常，只是那台服务器的工具不在表里。三种可见面：

- **横幅**（非 JSON 模式）：`MCP：N/M 台服务器已连接，K 个工具`，逐台列工具数或失败原因；
- **警告**：接线期的警告与错误在 **JSON 模式下一律走 stderr**——stdout 只写 JSONL，
  混进一行文本脚本就解析不了（M6-13 修的）；非 JSON 模式照常打到终端；
- **日志**：`mcp_server` 事件（`ok` / `tools` / `error` / `duration_ms`）。
  注意它在**接线期**记下，而 `--json` 的事件流订阅在接线之后——所以这条事件在日志里、
  **不在 JSONL 里**（首条事件仍是 `user_message`，M1 的零回归约定）。

### 2. 连接失败的常见原因

| 报错里的关键词 | 原因 |
|---|---|
| `McpLegacyServerError` / `不认识 server/discover` | 对端是 legacy 版（≤2025-11-25，用 `initialize` 握手）；本客户端只支持 `2026-07-28`，不做回退 |
| `McpUnsupportedVersionError` / `-32022` | 对端不支持 `2026-07-28`——错误里带着它支持的版本列表 |
| `McpServerCrashedError` / `退出码 N` | 子进程起不来或中途崩了；错误里带 stderr 末尾几行 |
| `McpTimeoutError` | 等 `server/discover` / `tools/list` / `tools/call` 超时（默认 30 秒，可在 `[[mcp]]` 里配 `timeout`） |
| `MCP 工具注册错误：…`（退出码 2） | 服务器的 `inputSchema` 用了校验器不认识的关键字（如 `oneOf`），或 `[[mcp.tools]]` 的 `path_args` 写错——装载期错误，不静默跳过 |

### 3. "为什么每次调 MCP 工具都问我？"

**默认如此**（Q13）：MCP 工具的 `ToolAccess` 是 opaque（`action="unknown"`），判定只能
ask / deny——"看起来只读"不是放行的理由。要免批，在 `config.toml` 里给那个工具映射路径参数：

```toml
[[mcp]]
name = "files"
command = ["python", "-m", "files_mcp"]

  [[mcp.tools]]
  name = "read_file"
  action = "read"          # read | write | exec
  path_args = ["path"]     # 必须是 inputSchema 里有的参数名
```

映射之后判定就能精确给出结论：边界内 allow、边界外 ask、宪法层 deny。
规则文件只判有路径的操作——对没映射路径的 opaque 工具够不着。

### 4. "工具结果里出现了 `[image 内容块，本客户端不展开]`"

本客户端只把 `text` 内容块展开成文本；其他类型（image / audio / resource）记成占位符。

### 5. "工具调用失败怎么看类别？"

日志里的 `mcp_tool_call` 事件带 `ok` / `error_kind` / `error`：
`protocol`（协议错，如未知工具 `-32602`）/ `tool`（`result.isError`——工具执行失败，
会作为可读结果交回模型）/ `timeout` / `crashed`（服务器崩了，这台的工具此刻都调不通，
重启会话可重新启动）/ `cancelled`。

### 6. 已知局限

- 没有第 2 级沙箱时，服务器子进程以你的身份运行（读得到 `~/.ssh`）——与 `bash` 同类；
- 服务器**中途新增的工具**不会出现在当前会话（启动时一次性 `tools/list` 固定，Q12），要重启；
- stdout 上的非 JSON 行会被记进客户端的 `stray_lines` 并跳过（不致命）；真没回复由超时兜底。

## 四·八、查委派与子智能体问题

委派在日志里是**父的一次普通工具调用**（`tool_call_started` / `tool_result`，工具名 `delegate`），
子智能体的事件带自己的 `agent_id` 与 `parent_id=父`，整棵树共用一个日志。

| 现象 | 看哪里 / 怎么办 |
|---|---|
| 委派被拒绝 | `delegate` 的工具结果以"错误：委派被拒绝：…"开头、`metadata.delegated=false`：边界更宽（工作区 / 档位 / 主机白名单）、深度额度用尽、子 id 非法都走这条；子**没有**被派生（日志里没有 `agent_spawned`） |
| 子智能体没跑成 | 父的工具结果里 `metadata.delegated=true` 但 `finish_reason="error"`：看 `metadata.result` 里的异常类型；子模型失败不会掀翻父循环 |
| 回传只有结论、没有依据 | 依据来自子日志里**成功**的 `read_file`（路径 + 行范围）与**实际执行过**的 `bash`（命令 + 退出码 / 超时），最多 12 条；子既没读文件也没跑命令时 `evidence:` 段写"- （无）" |
| `changes` 是空的 | 默认档看子的私有目录 `.meteor/agents/<child_id>/` 里有没有文件（清单是**目录扫描**，不靠模型自报；`__pycache__` 之类的缓存目录不算）；工程档看 diff 摘要 |
| 父的上下文里出现了子的中间过程 | 不该发生：父的投影只取自己那条血缘。用 `--json` 确认子的 `tool_result` 事件的 `agent_id` 是子而不是父；真的出现就是隔离被破坏，请报 issue |
| 同一份回传被算了两遍 | 子返回既进 `delegate` 工具结果又进 inbox，`drain_steering` 按 `child_id` 认重（回传被截断时也认），不该重复插 `harness_message`；看到两条就查两处的 `child_id` 是否一致 |
| 子 id 变成 `xxx-2` | 同名子智能体在整棵树与日志历史里查重后追加后缀——不是 bug |
| 父取消后子还在跑 | 不该发生：父令牌经 `parent.cancel.child()` 级联、父结束还会回收子树，批次取消经 `ctx.cancel` 也接到了子；仍看到子事件说明取消链断了 |

## 四·九、查自造工具（L2）问题

| 现象 | 看哪里 / 怎么办 |
|---|---|
| 注册失败 | `register_tool` 的工具结果写明原因：名字形状 / 重名（含本会话注册过的）/ 不支持的 Schema 关键字 / 未声明的占位符 / **引号内占位符**（防 `$(...)` 注入）/ 非 object Schema / 空说明书 / 超过 20 个上限 |
| 注册成功但模型看不到新工具 | 作用域沿树：只有**拥有者与它的后代**看得到，兄弟与父看不到；`--json` 里看下一次请求的 `tools` 表 |
| 工具被摘掉了 | 连续 6 轮没被调用，在拥有者自己的 turn 边界摘除（`tool_removed` 事件带 `tool_count`）；用过的不会被摘 |
| 审批提示里的命令和模板不一样 | 预期：审批 / 钩子 / 副作用记账看的是**渲染后**的命令（`Tool.command_of`），不是模板原文 |
| 注册本身会不会执行命令 | 不会：元工具声明 `side_effects=False`，一条 `process_spawn` 都不记 |

## 四·十、查 TUI 与待批准队列问题

| 现象 | 看哪里 / 怎么办 |
|---|---|
| TUI 起不来 | 无 TTY 时退出码 2 并指向 `-p` / `--json`（Textual 自己不降级，入口自己查 `isatty()`） |
| 按 Ctrl-C 直接退出了 | 两态：有任务在跑时第一次是协作取消、第二次强制中断；没有任务在跑时只清空输入行。退出用 `/exit` / Ctrl-Q / Ctrl-D |
| 待批准队列卡住 | 队列式审批器 FIFO、**跨智能体共享一把锁**（任何时刻最多一条在等）；人回答前别的智能体照常推进；退出时 `deny_all()`；`resolve` 的目标与请求无交集按拒绝收尾（fail-closed） |
| 审批事件对不上 | `approval_requested` / `approval_resolved` 成对；等锁期间被取消**不记任何事件**（请求还没发出）；审批器抛异常记 `approval_resolved(approved=False, approver="error")` |
| 旧分支的输出画到新分支的面板上 | 切分支后旧分支在途批次按 `epoch` 丢弃，面板 id 用单调序号（同一智能体在不同分支各有一个面板） |
| 子智能体面板是空的 | 子面板默认折叠（`Ctrl-O` 展开）；折叠期间内容照常记进面板历史 |

## 四·十一、查 API Key 与配置档案问题（ADR-0027）

| 现象 | 看哪里 / 怎么办 |
|---|---|
| 不知道 Key 存在哪 | `meteor keys list`：每行有 `storage=keyring` / `storage=file`、指纹（sha256 前 8 位，不是密钥）、`base_url` / `model`；`*` 标 active。元信息在 `~/.config/meteor/keys.toml`（`METEOR_KEYS_PATH` 可覆盖） |
| 怎么设置 / 切换 / 删除 | CLI：`meteor keys set <名字>`（交互不回显）、`meteor keys use <名字>`、`meteor keys remove <名字> --yes`；TUI：`/keys set <名字>`、`/keys use <名字>`、`/keys remove <名字> --yes`；脚本用 `meteor keys set <名字> --from-stdin` |
| 启动时提示"系统钥匙串不可用，已回退到 0600 文件" | `auto` 模式下钥匙串不可用（无 Secret Service / 无 Credential Manager / 未解锁 / 命令失败）。回退文件是**明文**（`0600`，不是加密）：`ls -l ~/.config/meteor/keys.toml` 确认权限，必要时 `chmod 600` |
| macOS 首次读取弹授权框 | 写入时已用 `-T <当前解释器>` 与 `-T /usr/bin/security` 信任两者；若仍弹窗点「始终允许」，或重新 `meteor keys set <名字>` 刷新信任。写入不会卡住：先删旧条目再添加 |
| `keys.toml 权限过宽（0644）…请执行 chmod 600` | 文件含回退明文密钥或指纹，读取时拒绝权限位含 group/other 的文件；`chmod 600 ~/.config/meteor/keys.toml` |
| 配置档案文件被拒绝读取 | 符号链接、属主不是当前用户、`version` 不受支持、`active` 不在 `profiles` 里或 TOML 损坏——按错误消息修；错误消息不含密钥 |
| 启动警告"config.toml 里的明文 api_key 已不推荐" | 用 `meteor keys set <名字>` 迁移并删除 `config.toml` 里的 `api_key` 行；优先级仍是 CLI > 环境变量 > 配置档案 > `config.toml` |
| 启动警告"`--api-key` 会出现在进程列表" | 改用 `meteor keys set <名字>` 或环境变量 `DEEPSEEK_API_KEY` |
| 指定 `--profile nope` 退出码 2 | 档案不存在；`meteor keys list` 看可选档案；`--profile` 只临时选择、不改 active |
| `/keys use` 提示"当前轮还在运行" | 热切换只允许在空闲时做（避免运行中的请求换栈）；等轮次结束或 Ctrl-C 取消后再切 |
| `/keys remove` 提示"是当前 active" | 先 `/keys use <其他档案>` 切走，再删 |
| 旧明文 `config.toml` 与档案同时存在 | 档案生效（在 `config.toml` 之前）；`Config.api_key_source` 记录实际来源（`cli` / `env` / `profile` / `config`） |
| 模型读 / 写 `keys.toml` 被拒 | 预期：宪法层（默认路径在 `CONSTITUTIONAL_TARGETS`，实际路径进 `constitutional_extra`）；`danger-full-access` 与规则 allow 也救不回来 |
| 为什么测试从不弹钥匙串 | `tests/conftest.py` 的 autouse 夹具设了 `METEOR_KEYS_PATH` 到临时目录与 `METEOR_KEY_BACKEND=file`；钥匙串逻辑用注入的假后端测试 |

## 五、常见环境问题速查

| 症状 | 原因与排查 |
|---|---|
| 本机 `FakeModel` 请求超时或报 `ReadTimeout` | 开启了系统代理，且调用方用了 `httpx.post()` 默认 `trust_env=True`。Meteor 的 `ChatCompletionsProvider` 已对回环地址自动关闭代理；自己写脚本测假模型时请用 `httpx.Client(trust_env=False)` |
| 缺少 API Key 报错（退出码 2） | 远端端点需要 `DEEPSEEK_API_KEY`（或 `METEOR_API_KEY`）、`meteor keys set <名字>` 保存的配置档案（`meteor keys use <名字>` 切换），或在 `~/.config/meteor/config.toml` 配置 `api_key` |
| TUI 启动即报"…不是终端（TTY），无法启动 TUI"（退出码 2） | stdin 或 stdout 不是 TTY（被管道、CI 或重定向接管）。改用 `meteor -p "任务"` 单次模式，或加 `--json` 输出事件流 |
| TUI 里看不到子智能体的输出 | 子智能体面板默认折叠（不刷屏）。按 `Ctrl-O` 展开全部子面板，或点标题单独展开；折叠期间的内容照常记在面板里 |
| TUI 里按 `y` / `n` 没反应 | 输入框始终聚焦，可打印字符都进了输入框。批准按 `F1`、拒绝按 `F2`（作用于队头） |
| TUI 里按 Ctrl-C 没有退出 | 两态：有任务在跑时第一次 Ctrl-C 是协作取消（沿树级联），第二次是强制中断；没有任务在跑时清空当前输入。退出用 `/exit`、Ctrl-Q 或 Ctrl-D |
| 工作区目录不存在（退出码 2） | `--workspace` 指向的目录不存在或不是目录；省略时默认当前目录 |
| 真实 DeepSeek 冒烟测试被跳过 | 默认安全跳过，显式执行 `DEEPSEEK_API_KEY=sk-... pdm run pytest -v tests/test_deepseek_smoke.py` |

## 相关

- [测试指南](testing.md)
- [原理 02 · 上下文装配](../10-concepts/02-context-assembly.md)
- [原理 03 · 工具](../10-concepts/03-tools.md)
- [原理 04 · 会话日志](../10-concepts/04-session-log.md)
- [原理 05 · 权限与审批](../10-concepts/05-permissions.md)
- [ADR-0017 · 会话存放位置与分叉语义](../20-design/decisions/0017-session-storage-and-fork.md)
- [ADR-0018 · 权限判定与审批接缝](../20-design/decisions/0018-permission-and-approval.md)
