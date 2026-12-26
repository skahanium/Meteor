# 测试指南

> 状态：已定稿

Meteor 的测试不依赖任何真实的模型服务——**所有需要模型的地方都用假模型**。
这一页讲三个工具怎么用：假模型、抓包、X 光片。

## 三个工具的关系

```
剧本（script）  →  假模型（fake_model）  →  抓包（captures）  →  X 光片（capture）
   说什么             按剧本回复              录下每个请求          打印"模型看到了什么"
```

- **剧本**：一个数组，第 N 项对应第 N 个请求；
- **假模型**：起一个本机 HTTP 服务器，按剧本回复，同时把每个请求原样录下来；
- **抓包**：JSONL 文件，一行一个"请求-回复"对；
- **X 光片**：把抓包渲染成可读的表格。

## 假模型

### 最简单的用法

```python
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies

script = parse_replies([{"text": "目录里有一个 notes.md。"}])

with FakeModel(script) as fake:              # 端口由操作系统分配
    base_url = fake.base_url                 # http://127.0.0.1:<端口>/v1
    # 本机回环请求务必传 trust_env=False，避免被系统代理劫持或超时
    with httpx.Client(trust_env=False) as client:
        response = client.post(f"{base_url}/chat/completions", json={...})
    captures = fake.captures                 # 录下来的请求-回复对
```

`parse_replies` 只接受正常回复；`parse_script` 还能解析故障步骤（返回 `ScriptStep | FaultStep`）。

### 剧本怎么写

```python
# 文本回复
{"text": "做完了。"}

# 工具调用（arguments 写成对象更清晰，加载时转成 API 那样的 JSON 字符串）
{"tool_calls": [{"name": "bash", "arguments": {"command": "ls -1"}}]}

# 指定结束原因（length = 撞到输出上限被截断）
{"text": "...", "finish_reason": "length"}

# 可选：显式覆盖 usage（不写时假模型按相邻请求前缀自动模拟缓存命中）
{"text": "...", "usage": {"prompt_tokens": 500, "prompt_tokens_details": {"cached_tokens": 400}}}
```

`finish_reason` 不写时自动推导：有工具调用是 `tool_calls`，否则是 `stop`。

### 九种故障

用来测 harness 的容错。写作 `{"type": "fault", "fault": "<名字>"}`：

| 故障 | 模拟什么 | 用来验证什么（M5 已落地） |
|---|---|---|
| `timeout` | 挂住不回，调用方必须自己超时放弃（`seconds` 可配） | 超时后重试、重试耗尽后如实失败 |
| `http_error` | 返回指定状态码（`status`）、响应体（`body`）与响应头（`headers`） | 5xx / 429 重试，401 / 404 不重试 |
| `empty_reply` | 200 但内容为空、也没有工具调用 | 零事件的空回复按可重试处理 |
| `truncated` | `finish_reason=length` 且工具参数是残缺 JSON（`tool_name` / `arguments_raw` 可配） | 整批工具不执行；连续截断熔断 |
| `malformed_stream` | SSE 流里混入非 JSON 的垃圾行；`stream=False` 时返回 200 的非 JSON 响应体 | 流式解析错误在零事件时可重试 |
| `stream_cut` | 流提前结束：先产出一个文本分片，然后不发 `finish_reason` 也不发 `[DONE]` 就关流 | 已产出 delta 后失败**不重试**（不出现重复文本） |
| `empty_stream` | 空流：200 的 SSE 响应零 chunk 就关流 | 零事件失败按可重试处理 |
| `connection_reset` | 发完响应头与首个分片后连接被截断（`Content-Length` 不匹配） | 连接中断后重试 |
| `retry_after` | 429 + `Retry-After` 响应头（`status` / `headers` / `body` 可配，默认 `Retry-After: 1`） | 按 `Retry-After` 等待（夹到 `max_delay`） |

`empty_reply` / `truncated` / `malformed_stream` 会遵循请求的 `stream` 标志
（`stream=True` 时走真实 SSE 分片返回），可直接测试流式循环的空回复重试与截断保护。

**`times`：同一故障连续 N 次**。故障项可带 `{"times": 2}`，解析时展开成连续 N 条
同样的故障——重试测试用它造"前 N 次失败后成功"的场景。

**故障也抓包**：抓包的 `reply` 记录 `{"fault": "...", ...}`，新故障的参数
（`status` / `headers` / `tool_name` / `arguments_raw`）都会保留，供剧本导出往返。

**响应头契约**：`ModelHTTPError.headers` 保留服务端响应头原文（大小写按服务端）；
读取用大小写不敏感的 `error.header("Retry-After")`，供 M5 重试策略决定退避延迟。
错误响应体读一半断连时仍抛 `ModelHTTPError`（不会漏成底层 httpx 异常）。

**剧本耗尽会返回 500**（`script_exhausted`），而不是悄悄给空回复——测试应该大声失败。

### 假模型保证什么

- **忠实**：抓包里的 `request` 是收到的原始请求体，一个字节都不改；
- **抓包先落账**：回响应之前就记下来，所以调用方读响应出错时也知道发了什么；
- **序号原子分配**：并发请求在锁内递增计数器，绝不会拿到重复步骤，且抓包按序号升序存储；
- **前缀缓存真实模拟**：相邻请求在 `model`、`tools` 与消息前缀逐字不变时，自动把命中的前缀计入
  `prompt_tokens_details.cached_tokens`，新增部分计入 `cache_creation_input_tokens`
  （模拟支持显式缓存写入的厂商；DeepSeek 真实响应没有该字段，`parse_usage` 的
  `cache_creation_tokens` 只认 `cache_creation_input_tokens`，见 M5-5 口径）；
  也可由剧本的 `usage` 字段覆盖。

**不保证的**：token 数是估算（字符数 ÷ 4）。真实 token 数由模型的分词器决定，
所以有 usage 报告时以它为准。

## X 光片

```bash
pdm run python -m meteor.testing.capture <抓包.jsonl>
```

输出四段：

1. **请求概览**——顶层字段、tools 与 messages 数量、是否流式、耗时；
2. **逐条消息**——角色、长度、前 90 个字符（超出标明"截断"）；
3. **前缀对比**——每一项标"旧（前缀）"或"新（本轮追加）"；
4. **token 账本**——估算值、真实 `prompt_tokens` 与缓存命中率（兼容 OpenAI 与 DeepSeek 的缓存字段），末尾汇总增长。

**前缀对比的规则**：不仅逐条比对 `messages`，也会先检查 `model` 与 `tools` 是否变更——
一旦前置的 `tools`/`model` 变动或某条历史消息被改写，它之后的所有项都标为"新"（前缀失效）。
这张表因此是"只追加，不改写"原则的验证器。

## 剧本导出与自检

```python
from meteor.testing.script import export_script, write_script, roundtrip_check

exported = export_script(captures)      # 抓包 → 剧本
write_script(exported, "script.json")   # 写成文件

roundtrip_check(captures)               # 往返有没有信息损失
roundtrip_check(captures, script)       # 这份剧本和抓包对得上吗
```

导出时 `arguments` 保持字符串形式（与 API 一致，往返无损）；
`stop` 与 `tool_calls` 是推导出来的，不写进剧本；`length` 以及故障参数
（`status` / `seconds` / `body` / `headers` / `tool_name` / `arguments_raw`）必须保留。
`roundtrip_check` 会完整核对文本、工具调用（含 `id` / `name` / `arguments`）、`finish_reason` 与故障参数。

**自检的价值**：剧本改了但抓包没重跑（或反之）时，它能报出来。

## 用真实 Meteor 对着假模型跑端到端

M1 完成后，不再需要临时脚本——直接让 `meteor` 对着 `FakeModel` 跑真实闭环即可验证
（自动化测试见 `tests/test_agent_loop.py::TestBasicAndMultiStepLoop::test_multi_step_read_file_and_bash_keeps_prefix_stable`）：

```bash
pdm run python -m meteor.testing.fake_model --script script.json --out /tmp/captures.jsonl
pdm run meteor -p "看看目录里有什么，再读一下 notes.md。" --base-url http://127.0.0.1:<端口>/v1 --json
pdm run python -m meteor.testing.capture /tmp/captures.jsonl
```

从 X 光片里可以直接读出两条规律：

- **前缀稳定**：第 2、3 次请求中 `[tools]` 与前面已有消息全部标为`旧（前缀）`，缓存命中率达到 82%；
- **首轮开销在说明书上**：M1 时点 2 个内置原语占 79%，到第 3 次请求被摊薄至 53%
  （当前默认注册 6 个工具，说明书固定成本更高——见 [原理 02](../10-concepts/02-context-assembly.md) 的现测数字）。

## 测试的三个层次

| 层 | 测什么 | 要不要模型 |
|---|---|---|
| 纯函数单测 | 剧本解析、X 光渲染、参数校验、上下文投影、配置加载 | 不要 |
| 假模型集成测试 | 模型适配器、核心循环 `run_agent`、双前端（JSON / REPL） | 假模型 |
| 真实模型冒烟测试 | `tests/test_deepseek_smoke.py`（`deepseek-chat` / `deepseek-reasoner`） | 需要 `DEEPSEEK_API_KEY`，**默认跳过** |

写测试时优先考虑纯函数层与假模型集成层——它们零成本、可离线复跑；
M5 收口后全套（1663 条）在本机约 18 秒跑完，其中大部分是假模型集成测试。

## 复跑 M4 的 2×2 压缩实验

```bash
pdm run python -m meteor.testing.compaction_experiment --all        # 3 个任务 × 4 格
pdm run python -m meteor.testing.compaction_experiment --cell C --task T3 --json
```

输出每格的完成率、轮数、估算输入 token、缓存命中、标记数、活锁命中与"本格是否可用于对比"的注记。
实验数字与结论见 [ADR-0014](../20-design/decisions/0014-context-edit-scheduling.md)。

## 架构守卫与回归测试

| 文件 | 守住什么 |
|---|---|
| `tests/test_architecture_guard.py` | 分层单向依赖；业务代码只有 `model/` 能导入 `httpx`；前端不碰核心私有属性 |
| `tests/test_agent_loop.py` | 原则 1 的 300 行硬上限、取消与截断下的 `tool_call_id` 配对、预算上限 |
| `tests/test_m1_review_fixes.py` | M1 复盘发现的六处缺陷（监听器故障隔离、序号唯一、工具返回契约等）的回归 |
| `tests/test_m4_fault_injection.py` | M4 压缩链路六格故障注入（畸形 metadata、账本重放、悬空 id、空 paths、空日志、确定性守卫） |
| `tests/test_sweep_rent.py` / `test_livelock_*.py` / `test_context_control_tools.py` | M4 清扫、活锁、模型自管与默认接线的回归 |
| `tests/test_truncation_policy.py` | M4-6 三档截断、完整输出落盘，以及真实循环接入分档的回归 |
| `tests/test_budget_ledger.py` | M5-5 账本纯函数：按缓存拆分计价（反例钉死不重复计费）、从日志重算、重放确定性、无价目表不算钱 |
| `tests/test_budget_wiring.py` | M5-6 预算接线：三种上限 + 连续截断熔断真实循环端到端、配置优先级、恢复/分叉保留预算与价目表 |
| `tests/test_interrupt_cleanup.py` | M5-7 中断清理：循环 finally 不变量、清理登记簿（`on_cancel` 挂载）、spill 关闭清理、SIGTERM/二次 Ctrl-C 强制中断、纯文本截断保护 |
| `tests/test_m5_dirs.py` | M5-8 目录与宪法层：`tmp/<id>` 与 `snapshots/<id>` 位置/权限、旧路径迁移、`constitutional_extra` 在 `danger-full-access` 与规则 allow 下仍 deny |
| `tests/test_snapshot.py` | M5-9 写前快照：逐字节前像、`existed=False`、失败/取消回滚与拒写、管道 `SnapshotEvent`/`reversible` 记账、宪法层不可读写、真实循环端到端 |
| `tests/test_undo.py` | M5-10 撤销核心：`plan_undo` 逆序/窗口/幂等/配对、`apply_undo` 还原与失败隔离、只追加 `UndoEvent`、确定性守卫 |
| `tests/test_undo_end_to_end.py` | M5-10 撤销端到端：多步写逐字节还原、不可逆跳过、日志前缀不变、CLI/REPL、缺失快照与脏日志、分叉回归 |
| `tests/test_m5_fault_injection.py` | M5-11 故障注入矩阵：重试耗尽、已产出增量后失败不重试、取消与重试竞争、全部降级目标失败、三种预算触顶、连续截断熔断、快照失败拒写、缺失快照撤销、恢复/分叉保留配置、预算与撤销的确定性守卫 |
| `tests/test_m5_review_fixes.py` | M5 收尾审视的回归用例：快照引用唯一、前像大小上限、同路径按捕获链逆序还原、`until_seq` 遮蔽跳过、管线核对快照引用、撤销提示；`Retry-After` 上限与有限性、全部 5xx 可重试、非有限配置值拒绝、尝试事件带模型名、成本上限缺价目表提示 |
| `tests/test_m5_review_hardening.py` | M5 收尾审视的回归用例：macOS 大小写变体路径被宪法层拒绝、`session_id` 与目录一致、`sessions/` 容器权限、悬空符号链接、spill 根目录是符号链接时不跟随、清理回调反注册、`abort_unfinished_turn` 如实返回、分叉失败不删孤儿目录 |
| `tests/test_session_budget.py` | 会话预算记录：`session.json` 的 `budget` 往返与旧文件兼容、新建 / 恢复 / 分叉的继承规则（命令行 > 会话记录 > 其余配置）、显式覆盖并更新记录、写回保持权限位、真实 CLI 下重启不再清零累计 token 上限 |
| `tests/test_undo_conflicts.py` | 撤销不覆盖之后的改动：写入后的内容指纹、文件被改 / 被删 / 变成符号链接或目录时不还原并报告、新建文件被编辑后不删除、旧日志无指纹时保持原行为、跳过原因进 `UndoEvent.skip_reasons`、真实 CLI 的 `--undo-last` |

## 前端监听器崩溃不会影响核心

写前端测试时要注意 `EventStream` 的故障隔离语义：监听器抛出的异常**不会**打断主循环，
它会被记入 `stream.listener_errors`，并在原事件之后追加一条 `ErrorEvent` 广播出去。

这意味着在测试里故意让渲染器抛异常时，`run_agent` 仍然正常跑完、日志里的
`tool_call_id` 仍然完整配对——这正是 `tests/test_m1_review_fixes.py` 断言的内容。

## 相关

- [开发指南](development.md)
- [原理 02 · 上下文装配](../10-concepts/02-context-assembly.md)
