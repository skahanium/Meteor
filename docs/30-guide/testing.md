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
  （内置原语默认注册 6 个工具、应用默认装配再追加第 7 个 ``delegate``，说明书固定成本更高——
  见 [原理 02](../10-concepts/02-context-assembly.md) 的现测数字）。

## 测试的三个层次

| 层 | 测什么 | 要不要模型 |
|---|---|---|
| 纯函数单测 | 剧本解析、X 光渲染、参数校验、上下文投影、配置加载 | 不要 |
| 假模型集成测试 | 模型适配器、核心循环 `run_agent`、双前端（JSON / TUI） | 假模型 |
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

## 复跑 M6-9 的 skills 三条件实验

```bash
pdm run python -m meteor.testing.skills_experiment --all           # 3 个任务 × 4 格
pdm run python -m meteor.testing.skills_experiment --cell A --task T3 --json
```

矩阵是 2×2：加载形态（tool result 可清扫 / 全文进 system section）× 有没有验证范围一节。
输出每格的 `system/请求` 与 `输入/请求` token（估算）、验证一节是否进上下文、清扫次数、
活锁命中；末尾检查生产装载器是否拒绝"缺验证一节"的技能。
实验数字与结论见 [ADR-0021](../20-design/decisions/0021-extension-points.md)。

## 复跑 M7-15 的委派成本实验

```bash
pdm run python -m meteor.testing.delegation_experiment --all          # 3 个任务 × 4 格
pdm run python -m meteor.testing.delegation_experiment --cell A --task T3 --json
```

矩阵是 2×2 + 直做基线：**A** = 委派 + 三段回传、**B** = 委派 + 只回结果、
**C** = 直做 + 只写结果、**D** = 直做 + 父自己写三段；任务 **T1** 读 8 份材料写总结、
**T2** 改文件并自跑测试、**T3** 两件独立的事并行。每格**独立目录 + 独立模型桩**
（`ScriptedProvider`，按 agent 分配剧本），跑前清掉该格目录残留，缓存状态不跨格泄漏；
四格共用同一张工具表（含 `delegate`），所以直做格只是剧本里不调它。

输出每格的父 / 子输入输出 token、父末次请求的消息数与字符数、回传（或最后一句回复，
看 `return_kind`）的字节与 token、依据条数、改动清单条数、上下文隔离是否成立
（**直做格是 `None` = 不适用**）；不成立时脚本自己记 ⚠ 注记（没真委派 / 改动清单为空 /
父请求里出现子读到的材料），并且 `main()` 返回 **1**——复跑与 CI 不会静默通过。

**口径**：token **全部是估算**——模型桩的 usage 是按前缀模拟的账本，而它本身就是
`estimate_tokens`（4 字符 1 token）算出来的，只用于比较；实测的只有字节数、消息条数、
请求次数、派生次数与隔离是否成立。**换 `--root` 会让数字整体平移**（工作区路径进系统提示的
environment 段），ADR 里的表格用默认根 `/tmp/meteor-m7-delegation` 复现。

**它回答不了完成率 / 遵循率 / 路由准确率**——模型桩按剧本回话，用它测"委派有没有用"
是循环论证。实验数字与结论见
[ADR-0023](../20-design/decisions/0023-agent-tree-and-delegation.md) 的「实验回答了什么」。

## M7 四张矩阵（委派 / 写隔离 / 审批 / 取消）

M7 的四张行为矩阵：**每格一个独立用例**——同一张矩阵内不重复用同一个用例；跨矩阵可以复用
（同一个用例同时是两条不同性质的证据，例如"委派中父取消"既属委派矩阵也属取消矩阵）。
`tests/test_m7_matrices.py` 会**解析本节表格**并逐条核对：四张矩阵都在、每格都有用例、
同一矩阵内用例不重复、每个用例在对应测试文件里**真实存在**（AST 核对类名与函数名）——
矩阵与代码漂移时测试会变红（与"守卫条数与文档一致"同类）。

### 矩阵一 · 委派（delegate）

| # | 单元格 | 期望 | 用例 |
|---|---|---|---|
| D1 | 不给 `boundary`（默认档） | 子写主工作区被拒、只写自己的私有目录（**读工作区零打扰那一半见 W11**） | `tests/test_m7_delegate.py::TestBoundaryAndDepth::test_default_child_boundary_is_write_isolated` |
| D2 | 显式更宽的档位 | 拒绝并给可读原因，不派子 | `tests/test_m7_delegate.py::TestBoundaryAndDepth::test_wider_mode_is_rejected` |
| D3 | 显式更宽的工作区 | 同上 | `tests/test_m7_delegate.py::TestBoundaryAndDepth::test_wider_workspace_is_rejected` |
| D4 | 显式更宽的主机白名单 | 同上 | `tests/test_m7_delegate.py::TestBoundaryAndDepth::test_wider_hosts_are_rejected` |
| D5 | 深度额度用尽 | `DepthLimitError`，父拿到可读错误 | `tests/test_m7_delegate.py::TestBoundaryAndDepth::test_depth_limit_is_enforced_by_delegate` |
| D6 | 真实端到端（父委派 → 子跑完） | 父拿到 `result` / `evidence` / `changes` 三段 | `tests/test_m7_delegate.py::TestDelegateEndToEnd::test_parent_delegates_and_receives_three_part_return` |
| D7 | 子写了文件 | 改动清单出现在回传里 | `tests/test_m7_delegate.py::TestDelegateEndToEnd::test_child_changes_are_listed_in_return` |
| D8 | 子返回进父 inbox | 已是 `delegate` 工具结果时不重复插消息 | `tests/test_m7_delegate.py::TestDelegateEndToEnd::test_child_return_is_delivered_to_parent_inbox_without_duplicate_message` |
| D9 | 嵌套委派（子再派孙） | 孙的改动浮到父的回传 | `tests/test_m7_delegate.py::TestNestedDelegation::test_grandchild_changes_surface_in_parent_return` |
| D10 | 并行委派两个子 | 互不污染 | `tests/test_m7_delegate.py::TestParallelDelegation::test_two_parallel_delegations_do_not_pollute_each_other` |
| D11 | 子智能体的模型侧失败（剧本缺失 → `ScriptedAgentMissing`） | 父拿到错误回传、循环继续 | `tests/test_m7_delegate.py::TestErrorPaths::test_child_model_failure_returns_error_but_parent_continues` |
| D12 | 缺 `task` 参数 | schema 拦下 | `tests/test_m7_delegate.py::TestErrorPaths::test_missing_task_is_rejected_by_schema` |
| D13 | 父在子运行中取消 | 子停并被回收 | `tests/test_m7_delegate.py::TestCancelAndModelStack::test_parent_cancel_stops_running_child_and_reaps_it` |
| D14 | 空回传 | 三段恒存在（"（无）"/"（无改动）"） | `tests/test_m7_delegate.py::TestReturnFormat::test_three_sections_always_present_even_when_empty` |
| D15 | 依据很多 | 去重且受 12 条上限约束 | `tests/test_m7_delegate.py::TestReturnFormat::test_evidence_is_deduplicated_and_bounded` |
| D16 | 工具说明书 | 写明"什么时候不该用" | `tests/test_m7_delegate.py::TestDescriptionAndRegistry::test_description_discourages_misuse` |
| D17 | 工具表顺序 | `delegate` 追加在内置原语之后（不抖前缀） | `tests/test_m7_delegate.py::TestDescriptionAndRegistry::test_delegate_is_appended_after_builtins_in_stable_order` |

### 矩阵二 · 写隔离（默认档私有目录 + 工程档 worktree）

| # | 单元格 | 期望 | 用例 |
|---|---|---|---|
| W1 | 私有目录创建 | `0o700` | `tests/test_m7_write_isolation_private.py::TestPrivateDirLifecycle::test_prepare_creates_private_directory_with_0o700_permissions` |
| W2 | 非法 agent id（`..` / 分隔符 / 空串） | 拒绝 | `tests/test_m7_write_isolation_private.py::TestPrivateDirLifecycle::test_prepare_rejects_unsafe_ids` |
| W3 | 同名残留目录 | 派生前清掉，不混进本轮清单 | `tests/test_m7_write_isolation_private.py::TestPrivateDirLifecycle::test_prepare_clears_same_name_residual_directory` |
| W4 | 容器被符号链接占用 | 拒绝（不把写隔离目录指到工作区外） | `tests/test_m7_write_isolation_private.py::TestPrivateDirLifecycle::test_prepare_refuses_symlinked_container` |
| W5 | 清单扫描 | 相对路径；符号链接文件 / 目录不进 | `tests/test_m7_write_isolation_private.py::TestPrivateDirLifecycle::test_scan_returns_workspace_relative_files_and_ignores_symlinks` |
| W6 | 清单扫描 | 缓存 / 元数据目录不进（M7-16 补） | `tests/test_m7_write_isolation_private.py::TestPrivateDirLifecycle::test_scan_excludes_cache_and_metadata_dirs` |
| W7 | 两档排除口径 | 默认档排除名单 = 工程档 − `.meteor`（元测试） | `tests/test_m7_write_isolation_private.py::TestPrivateDirLifecycle::test_excluded_names_match_the_worktree_tier` |
| W8 | 写私有目录 | allow | `tests/test_m7_write_isolation_private.py::TestEngineWriteIsolation::test_write_inside_private_dir_is_allowed` |
| W9 | 写主工作区 | deny（`workspace-write` 与 `danger-full-access` 都拦） | `tests/test_m7_write_isolation_private.py::TestEngineWriteIsolation::test_write_to_main_workspace_is_denied` |
| W10 | 规则 allow | 救不回写隔离 | `tests/test_m7_write_isolation_private.py::TestEngineWriteIsolation::test_write_rule_allow_cannot_bypass_write_isolation` |
| W11 | 读主工作区 | 零打扰（不 ask） | `tests/test_m7_write_isolation_private.py::TestEngineWriteIsolation::test_read_main_workspace_is_allowed_without_approval` |
| W12 | 写隔离下的 `bash` | 无第 2 级沙箱 ask、有则 OS 强制 | `tests/test_m7_write_isolation_private.py::TestEngineWriteIsolation::test_bash_is_ask_when_os_sandbox_not_enforced_and_allow_when_enforced` |
| W13 | 沙箱策略 | 可写根只含私有目录 | `tests/test_m7_write_isolation_private.py::TestSandboxPolicyWriteIsolation::test_policy_writable_roots_only_contain_private_dir` |
| W14 | 会话关闭 | 清理已登记目录与空容器 | `tests/test_m7_write_isolation_private.py::TestSessionCleanupPolicy::test_session_close_cleans_private_dirs_and_containers` |
| W15 | 异常中断的孤儿目录 | 会话关闭时一并回收 | `tests/test_m7_write_isolation_private.py::TestSessionCleanupPolicy::test_session_close_cleans_orphan_private_dirs_from_abnormal_session` |
| W16 | 端到端 | 子写不了主工作区、父能写 | `tests/test_m7_write_isolation_private.py::TestDelegateWriteIsolationE2E::test_child_cannot_write_main_workspace_but_parent_can` |
| W17 | 端到端 | 回传 `changes` 与私有目录逐条一致 | `tests/test_m7_write_isolation_private.py::TestDelegateWriteIsolationE2E::test_returned_changes_match_private_dir_files_item_by_item` |
| W18 | 端到端 | 父合并产物后主工作区才变 | `tests/test_m7_write_isolation_private.py::TestDelegateWriteIsolationE2E::test_main_workspace_changes_only_after_parent_merges_artifact` |
| W19 | 工程档创建 | 基于 `HEAD`、分支 `meteor/<id>`、`.meteor` 被忽略 | `tests/test_m7_write_isolation_worktree.py::TestWorktreeCreate::test_create_uses_head_branch_and_ignores_meteor` |
| W20 | 主工作区有未提交改动（`create_worktree` 层） | 按 D8 **拒绝创建**：不自动 stash、不留 worktree 与分支 | `tests/test_m7_write_isolation_worktree.py::TestWorktreeCreate::test_create_refuses_when_main_workspace_has_uncommitted_changes` |
| W21 | 主工作区脏 | 按 D8 拒绝并给可读原因、不留残留 | `tests/test_m7_write_isolation_worktree.py::TestInheritedWorktree::test_dirty_workspace_rejects_spawn_with_readable_reason_and_no_leftovers` |
| W22 | 非 Git 仓库 | 降级默认档 + 事件告知父 | `tests/test_m7_write_isolation_worktree.py::TestInheritedWorktree::test_non_git_workspace_degrades_to_private_dir_and_notifies_via_event` |
| W23 | 零 commit 仓库 | 同上 | `tests/test_m7_write_isolation_worktree.py::TestInheritedWorktree::test_zero_commit_repo_degrades_and_notifies` |
| W24 | 工程档改动清单 | `M/A/D` 摘要且排除缓存 | `tests/test_m7_write_isolation_worktree.py::TestWorktreeChanges::test_changes_include_modified_added_deleted_and_exclude_cache` |
| W25 | 合并 | 文本 / 新增 / 删除 / 二进制无损，合并后清理 | `tests/test_m7_write_isolation_worktree.py::TestWorktreeMerge::test_merge_applies_text_new_delete_and_binary_then_cleans` |
| W26 | 合并冲突 | 原子失败、不覆盖主工作区、保留 worktree | `tests/test_m7_write_isolation_worktree.py::TestWorktreeMerge::test_merge_conflict_fails_atomically_and_keeps_main_and_worktree` |
| W27 | 子自己 commit | 合并时被拒 | `tests/test_m7_write_isolation_worktree.py::TestWorktreeMerge::test_child_commit_is_rejected_by_merge` |
| W28 | 只读父在 `delegate` 里申请工程档 | 拒绝并给可读原因（工程档要写 worktree，只读边界不能放宽） | `tests/test_m7_write_isolation_worktree.py::TestWorktreeEndToEnd::test_read_only_engineering_request_is_rejected_with_readable_reason` |
| W29 | 工程档子派孙 | 只能派只读孙 | `tests/test_m7_write_isolation_worktree.py::TestInheritedWorktree::test_engineering_child_can_only_delegate_read_only_grandchildren` |
| W30 | 父异常退出 | 孤儿 worktree 被回收 | `tests/test_m7_write_isolation_worktree.py::TestWorktreeCleanup::test_orphan_recovery_after_parent_abnormal_exit_leaves_no_orphans` |
| W31 | 会话关闭 | worktree 与分支清干净 | `tests/test_m7_write_isolation_worktree.py::TestWorktreeCleanup::test_session_close_cleans_worktrees_and_notifies_nothing_left` |
| W32 | 端到端 | 子改码自测通过、父显式合并后落地 | `tests/test_m7_write_isolation_worktree.py::TestWorktreeEndToEnd::test_child_modifies_code_runs_tests_and_parent_merges_explicitly` |
| W33 | Seatbelt 下子 `bash` | 只写 worktree、写不了主工作区 | `tests/test_m7_write_isolation_worktree.py::TestWorktreeUnderSeatbelt::test_child_bash_writes_inside_worktree_but_not_main_workspace` |
| W34 | 继承层直接派生「只读 + 工程档」子规格 | **不拒绝也不建 worktree**：子保持 `read-only`、`write_root is None`、无 `meteor/<id>` 分支 | `tests/test_m7_write_isolation_worktree.py::TestInheritedWorktree::test_read_only_child_skips_worktree_and_stays_read_only` |

### 矩阵三 · 审批（approval）

| # | 单元格 | 期望 | 用例 |
|---|---|---|---|
| A1 | 批准一个路径 | 第二个路径要重新批 | `tests/test_approval.py::TestApproveConcreteValues::test_second_path_needs_fresh_approval` |
| A2 | 批准一个文件 | 不等于批准它的目录 | `tests/test_m6_grants_sandbox.py::TestApproveIsAValueNotARule::test_approving_one_file_does_not_approve_its_directory` |
| A3 | 批准请求外的目标 | 拒绝 | `tests/test_approval.py::TestApproveConcreteValues::test_approving_outside_request_is_rejected` |
| A4 | 重试同一调用 | 重新问 | `tests/test_approval.py::TestApproveConcreteValues::test_retry_of_same_call_asks_again` |
| A5 | grant | 不进上下文 | `tests/test_approval.py::TestApproveConcreteValues::test_grants_do_not_leak_into_context` |
| A6 | 没有审批器 | 一律拒绝（fail-closed） | `tests/test_approval.py::TestFailClosed::test_no_approver_denies` |
| A7 | 审批器抛异常 | 拒绝 | `tests/test_approval.py::TestFailClosed::test_approver_exception_denies` |
| A8 | 审批器返回垃圾 | 拒绝 | `tests/test_approval.py::TestFailClosed::test_garbage_response_denies` |
| A9 | 用户拒绝 | 提示只说"这一次" | `tests/test_approval.py::TestFailClosed::test_user_rejection_says_only_this_time` |
| A10 | 审批等待 | 不受判定超时影响 | `tests/test_approval.py::TestFailClosed::test_approval_is_not_subject_to_decision_timeout` |
| A11 | 并行 ask | 被一把锁串行 | `tests/test_approval.py::TestSerialization::test_parallel_asks_are_serialized_by_lock` |
| A12 | 审批请求内容 | 带规范化后的具体目标 | `tests/test_approval.py::TestRequestContent::test_request_carries_concrete_normalized_targets` |
| A13 | `read-only` 下的写 | deny 而不是 ask | `tests/test_approval.py::TestRequestContent::test_read_only_write_is_denied_not_asked` |
| A14 | 宪法层目标 | 不问人直接 deny | `tests/test_bash_grants.py::TestGrantPaths::test_constitutional_grant_is_denied_without_asking` |
| A15 | 宪法层 + 规则 allow | 仍然 deny | `tests/test_permission_engine.py::TestEngineConstitutional::test_constitutional_deny_survives_allow_rule` |
| A16 | 只读根（技能目录）写 | 所有档位都 deny | `tests/test_m6_skills.py::TestSkillsAreNotWritable::test_engine_denies_writes_to_readonly_roots_in_every_mode` |
| A17 | 无人值守 `DenyAllApprover` | `ask` 立即返回拒绝（`approved=False`、`targets=()`、`approver="deny-all"`） | `tests/test_approval.py::TestProtocol::test_deny_all_returns_rejection_immediately` |
| A18 | 队列式审批器（跨智能体） | FIFO | `tests/test_m7_tui_skeleton.py::TestQueueApprover::test_concurrent_asks_are_answered_fifo` |
| A19 | 队列里已取消的等待者 | 被摘除 | `tests/test_m7_tui_skeleton.py::TestQueueApprover::test_cancelled_waiter_is_removed_from_queue` |
| A20 | resolve 的目标越界 | 按拒绝收尾（fail-closed） | `tests/test_m7_tui_skeleton.py::TestQueueApprover::test_targets_outside_the_request_deny_instead_of_approving_nothing` |
| A21 | 队头已取消 | 跳过它 | `tests/test_m7_tui_skeleton.py::TestQueueApprover::test_resolve_skips_a_cancelled_head` |
| A22 | 退出 TUI | 拒绝所有待批准 | `tests/test_m7_tui_skeleton.py::TestMeteorApp::test_quit_denies_pending_approvals` |
| A23 | 等批准期间 | 别的智能体照常推进 | `tests/test_m7_tui_panels.py::TestApprovalQueue::test_waiting_approval_is_shown_and_does_not_block_other_agents` |
| A24 | 拒绝 | 记账并继续本轮 | `tests/test_m7_tui_panels.py::TestApprovalQueue::test_denied_approval_is_recorded_and_turn_continues` |
| A25 | 跨智能体审批 | 共享一把锁（峰值为 1） | `tests/test_m7_tui_panels.py::TestApprovalQueue::test_shared_approval_lock_serializes_asks_across_agents` |
| A26 | 审批事件 | 异常也要 resolve（不留悬挂） | `tests/test_approval.py::TestApprovalEvents::test_approver_exception_still_resolves_the_request` |

### 矩阵四 · 取消（cancel）

| # | 单元格 | 期望 | 用例 |
|---|---|---|---|
| C1 | 父取消 | 级联到子 | `tests/test_m7_agent_tree.py::TestCancelAlongTree::test_parent_cancel_cascades_to_child` |
| C2 | 子取消 | 不影响父 | `tests/test_m7_agent_tree.py::TestCancelAlongTree::test_child_cancel_does_not_affect_parent` |
| C3 | 父取消（`run_agent` 内） | 子被回收 | `tests/test_m7_agent_tree.py::TestCancelAlongTree::test_parent_cancel_reaps_children_on_run_agent` |
| C4 | 父换新令牌 | 仍然回收子 | `tests/test_m7_agent_tree.py::TestCancelAlongTree::test_replace_cancel_still_reaps_children_on_new_token` |
| C5 | 父抛未捕获异常 | 子被回收 | `tests/test_m7_agent_tree.py::TestCancelAlongTree::test_uncaught_exception_reaps_children` |
| C6 | 子运行中取消 | 只停子 | `tests/test_m7_agent_tree.py::TestRunAgentEndToEnd::test_child_cancel_mid_run_stops_child_only` |
| C7 | `discard_subtree` | 取消令牌 | `tests/test_m7_agent_tree.py::TestFinishAndEvents::test_discard_subtree_cancels_tokens` |
| C8 | `discard_subtree` | 先收叶子再收父 | `tests/test_m7_agent_tree.py::TestFinishAndEvents::test_discard_subtree_finishes_leaves_first` |
| C9 | 父 run 出错 | 子树结束且不留悬空 `tool_call_id` | `tests/test_m7_inheritance.py::TestCancelCascade::test_parent_run_error_ends_subtree_without_dangling_tool_call` |
| C10 | 父异常结束 | 丢弃子树 | `tests/test_m7_inheritance.py::TestCancelCascade::test_parent_abnormal_end_discards_subtree` |
| C11 | 树级预算触顶 | 取消整棵树 | `tests/test_m7_inheritance.py::TestTreeBudget::test_tree_budget_exhaustion_stops_whole_tree` |
| C12 | 委派中父取消 | 子停并回收（与 D13 同一用例，跨矩阵复用） | `tests/test_m7_delegate.py::TestCancelAndModelStack::test_parent_cancel_stops_running_child_and_reaps_it` |
| C13 | inbox 已取消 | 不消费、不写事件 | `tests/test_m7_inbox.py::TestInboxAndDrain::test_drain_does_not_consume_when_cancelled` |
| C14 | 轮次中途取消 + 排队的转向 | 取消优先 | `tests/test_m7_inbox.py::TestSteeringEndToEnd::test_cancel_wins_over_queued_steering_mid_turn` |
| C15 | TUI 第一次 Ctrl-C | 协作取消；第二次强制 | `tests/test_m7_tui_commands.py::TestTwoStateCtrlC::test_first_ctrl_c_cancels_then_second_forces` |
| C16 | 模型听话 | 协作取消就够 | `tests/test_m7_tui_commands.py::TestTwoStateCtrlC::test_cooperative_cancel_is_enough_when_model_listens` |
| C17 | 输入态 Ctrl-C | 清空输入不退出 | `tests/test_m7_tui_commands.py::TestTwoStateCtrlC::test_ctrl_c_in_input_state_clears_input_and_does_not_exit` |
| C18 | 运行中退出 | 不留悬空 `tool_call_id` | `tests/test_m7_tui_commands.py::TestTwoStateCtrlC::test_quit_during_turn_leaves_no_dangling_tool_call` |
| C19 | SIGTERM | 协作取消 | `tests/test_m7_tui_skeleton.py::TestCtrlC::test_sigterm_cancels_a_tui_turn_cooperatively` |
| C20 | TUI 信号处理器 | 不装 SIGINT、只装 SIGTERM | `tests/test_m7_tui_skeleton.py::TestCtrlC::test_tui_installer_skips_sigint_but_keeps_sigterm` |
| C21 | 审批等待中取消 | 记 cancelled resolution | `tests/test_approval.py::TestApprovalEvents::test_cancel_during_approval_records_cancelled_resolution` |
| C22 | 等审批锁期间取消 | 协作、不留孤儿 | `tests/test_approval.py::TestApprovalEvents::test_cancel_while_waiting_for_the_lock_is_cooperative_and_leaves_no_orphan` |
| C23 | 退避期间取消 | 不重试也不降级 | `tests/test_m5_fault_injection.py::TestCancelRacesRetry::test_cancel_during_backoff_neither_retries_nor_falls_back` |

## 跑沙箱逃逸矩阵（M6-4）

逃逸矩阵**跑在真实 `sandbox-exec` 上**，不是 mock——它把"拦得住"从一句结论变成可回归的断言：

```bash
pdm run pytest -q tests/test_m6_sandbox_escape.py -v     # 32 格：28 格真实 Seatbelt + 4 格降级
pdm run pytest -q tests/test_m6_sandbox_bash.py           # bash 接线的越界与边界内行为
pdm run pytest -q tests/test_m6_seatbelt_profile.py       # profile 渲染与策略生成（纯函数）
pdm run pytest -q tests/test_m6_sandbox_detect.py         # 探测与降级（任意平台可跑）
pdm run pytest -q tests/test_m6_grants_sandbox.py         # 授权联动与 read-only 语义
```

**哪些用例会 skip、为什么**：

- 只有**需要真实 Seatbelt** 的格子挂 `requires_seatbelt`（`skipif(not probe_sandbox().available)`，
  reason 写明"本机没有可用的 Seatbelt：<探测原因>"）——没有第 2 级的机器上它们会 skip，
  但**降级路径的格子永不 skip**（`TestDegradedPathNeverSkips` 注入平台标识，任何机器都能跑）；
- 逃逸用例**不能放在 pytest 的 `tmp_path` 里**当"工作区外"：它在 `/private/var/folders` 下，
  而那是策略里的**可写临时根**——"沙箱挡住写"那格会**假通过**。矩阵用 `/tmp` 下的 mkdtemp；
- 每格都有**无沙箱反向验证**（先确认"不加沙箱时这条命令本来会成功"），
  否则"被拒"可能只是文件不存在、权限不够或命令写错了；
- 这条纪律由 `tests/test_m6_review_fixes.py::TestDegradedPathSkipDiscipline` 守着
  （降级类上不许挂 marker、每个 marker 必须带 reason）；
- "每格一个独立用例"里的**参数化算多格**：`TestProfileSemantics::test_deny_wins_regardless_of_order`
  是 `@pytest.mark.parametrize` 两组参数（deny 在前 / 在后），算**两格**——32 格是这么数出来的。

## 假 MCP 服务器（M6-10）

`src/meteor/testing/fake_mcp.py` 是一个**最小 stdio MCP 服务器**：一行一条 JSON-RPC 2.0
消息，stdout 只写 MCP 消息、日志走 stderr。它和假模型一样是"只对剧本负责"——**第 N 个请求
（有 `id` 的消息）消耗剧本第 N 步**，通知（无 `id`）只进抓包、不消耗步骤。

现行规范是 **2026-07-28**（无状态：没有 `initialize` 握手，每个请求在 `_meta` 里带协议版本，
先 `server/discover` 再 `tools/list` → `tools/call`）；`initialize` 是 `2025-11-25` 及更早的
legacy 做法——假服务器两代都能演（形状由 `discover_result()` / `initialize_result()` 给出）。

```bash
pdm run python -m meteor.testing.fake_mcp --script script.json --captures captures.jsonl
```

剧本每一步是三者之一：

```json
{"result": {"resultType": "complete", "supportedVersions": ["2026-07-28"], "capabilities": {"tools": {}}, "ttlMs": 3600000, "cacheScope": "public"}}
{"error": {"code": -32602, "message": "bad params"}}
{"type": "fault", "fault": "tool_error", "text": "boom"}
```

测试里用 `discover_result()`（modern）/ `initialize_result()`（legacy）/
`tools_list_result(tools)` / `tool_text_result(text)` / `unsupported_version_error(...)`
造常用回复，不必手写信封。

九种可注入故障（`fake_mcp.FAULTS`）：

| 故障 | 行为 | 测什么 |
|---|---|---|
| `handshake_error` | 回 JSON-RPC 错误（默认 -32603） | 握手失败 |
| `unknown_method` | 回 -32601 Method not found | 客户端问了服务器不会的方法 |
| `tool_not_found` | 回 -32602 Unknown tool | 调了不存在的工具 |
| `tool_error` | 回 `result.isError = true`（**不是** JSON-RPC 错误） | 工具执行错误 ≠ 协议错误 |
| `timeout` | 不回，挂住 `seconds` 秒 | 客户端超时 |
| `crash` | 不回，记完抓包以 `exit_code` 退出 | 进程崩溃 |
| `oversized` | 回 `size` 个字符的文本结果（默认 200 000） | 截断 |
| `garbage_stdout` | 先写一行非 JSON，再回正常工具结果 | 行解析容错 |
| `stderr_flood` | 先往 stderr 灌 `lines` 行（默认 2000，可带 `text`）再回正常工具结果 | 客户端**有没有在读 stderr**（不读会塞满管道、服务器卡死） |

另外按 JSON-RPC 回两种协议错误：行不是 JSON → `-32700`；消息没有字符串 `method` → `-32600`
（这两种**不消耗剧本步骤**）。剧本用完时回 `-32603 script exhausted`——大声失败，不静默。

**抓包**一行一条：收到什么、回了什么（`reply`）、什么故障（`fault` / `fault_params`）、
有没有垃圾行（`garbage_lines`）。`load_captures(path)` 读回；
`export_script(captures)` 从抓包反推剧本，`roundtrip_check(captures, script)` 检查往返无损
（照 `script.py` 的同名函数）。

协议要点与"必选 / 可选 / 不做"的结论见
[ADR-0021](../20-design/decisions/0021-extension-points.md)（MCP 一节）；
服务器清单怎么写见 [配置项参考](../40-reference/config.md)。

## 多智能体测试基座（M7-2）

多智能体用例有两个新问题，假模型（HTTP 服务器）**不擅长**回答：

1. **剧本按全局序号分配**——两个子智能体并发请求时，"哪一步属于谁"取决于谁先到达，
   测试因此不确定；它的前缀缓存模拟也按全局上一条请求算；
2. **组一棵树要手写十几个字段**——`tests/test_agent_loop.py:38` 的 `make_agent`
   硬编码 `id="root"`，没有 parent / depth / 子句柄工厂。

M7-2 的两个模块补上这两块（**它们不替代假模型**：HTTP 假模型测端到端，
这两个桩测并发与确定性）：

### `testing/scripted.py`：按 agent 分配剧本的进程内 ModelProvider

```python
from meteor.testing.scripted import ScriptedProvider
from meteor.testing.script import parse_replies

provider = ScriptedProvider({
    "root": parse_replies([{"text": "开始委派"}]),
    "child-a": parse_replies([{"text": "A 的结论"}]),
    "child-b": parse_replies([{"text": "B 的结论"}]),
})
```

- **身份怎么来的**：`ModelRequest.cache_key` 就是装配器填的 `agent_id`
  （`context/assembler.py:124`）——每个 agent 读自己那条剧本，序号独立；
- **缓存模拟按 agent 分别比对**——交错请求不会把命中算乱；
- **大声失败**：未知 agent（`ScriptedAgentMissing`）、剧本耗尽（`ScriptExhausted`）、
  没有 `cache_key` 的请求（`ScriptedAgentMissing`）都显式抛错；
- **纯进程内**：没有线程、不 sleep、不读时间；`stream()` 逐块 `yield`
  `TextDelta` / `ToolCallDelta` / `MessageDone`；
- **确定性**：同一剧本 + 同一请求跑三次，事件序列与 token 数字**逐字段相同**
  （`tests/test_m7_harness.py` 有断言）。

### `testing/tree_harness.py`：树夹具

```python
from meteor.testing.tree_harness import AgentTree, small_tree

tree = small_tree(provider, tmp_path)          # 根 + 两个子节点
tree = AgentTree(workspace=tmp_path, provider=provider, start_depth=3)
tree.root()
tree.child("a")                                # parent_id="root"，max_depth=2
tree.child("a1", parent="a")                   # parent_id="a"，max_depth=1
```

- 树里所有节点**共用同一个日志**（`tree.log`）与同一个事件流——`validate_log` 的序号连续性要求；
- `tree.by_child(parent)` / `tree.parent_of(id)` / `tree.events_of(id)` 是只读视图；
- **接真的父子指针**（M7-3 后）：`tree.child("a")` 会接上 `parent` / `children` / `depth`
  与 `parent.cancel.child()`，与 `agent/tree.py` 的 `spawn_child` 同形（只是不写
  `agent_spawned` 日志事件——树的真实派生走 `spawn_child` / `spawn_inherited_child`）；
- `max_depth` 沿树递减（`max(0, parent - 1)`）；深度校验与 `DepthLimitError` 在
  `agent/tree.py`；
- `tree.log` 里子智能体的每条事件都带 `parent_id`（`small_tree` 的用例断言了这点）；
- `ScriptedProvider` 只做正常回复：剧本里的故障步骤抛 `ScriptedFaultUnsupported`
  （独立异常类，不与"缺剧本"的 `ScriptedAgentMissing` 混为一谈）。

### 确定性比较要剔除计时字段

`tests/test_m7_harness.py` 的 `_drain()` 剔除两个字段：`ts`（UTC 时间戳）与
`duration_ms`（`ToolResultEvent` 等事件的墙钟计时）。它们**不是状态**，每次运行必然不同。
另外注意 `tests/test_m7_harness.py` 有一条守门用例：本文件**不允许对
`asyncio.sleep` / `time.sleep` 的调用**（AST 检查）——"不靠 sleep"不是口头约定。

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
| `tests/test_undo_end_to_end.py` | M5-10 撤销端到端：多步写逐字节还原、不可逆跳过、日志前缀不变、CLI 入口（TUI `/undo` 的用例在 `tests/test_m7_tui_commands.py`）、缺失快照与脏日志、分叉回归 |
| `tests/test_m5_fault_injection.py` | M5-11 故障注入矩阵：重试耗尽、已产出增量后失败不重试、取消与重试竞争、全部降级目标失败、三种预算触顶、连续截断熔断、快照失败拒写、缺失快照撤销、恢复/分叉保留配置、预算与撤销的确定性守卫 |
| `tests/test_m5_review_fixes.py` | M5 收尾审视的回归用例：快照引用唯一、前像大小上限、同路径按捕获链逆序还原、`until_seq` 遮蔽跳过、管线核对快照引用、撤销提示；`Retry-After` 上限与有限性、全部 5xx 可重试、非有限配置值拒绝、尝试事件带模型名、成本上限缺价目表提示 |
| `tests/test_m5_review_hardening.py` | M5 收尾审视的回归用例：macOS 大小写变体路径被宪法层拒绝、`session_id` 与目录一致、`sessions/` 容器权限、悬空符号链接、spill 根目录是符号链接时不跟随、清理回调反注册、`abort_unfinished_turn` 如实返回、分叉失败不删孤儿目录 |
| `tests/test_session_budget.py` | 会话预算记录：`session.json` 的 `budget` 往返与旧文件兼容、新建 / 恢复 / 分叉的继承规则（命令行 > 会话记录 > 其余配置）、显式覆盖并更新记录、写回保持权限位、真实 CLI 下重启不再清零累计 token 上限 |
| `tests/test_undo_conflicts.py` | 撤销不覆盖之后的改动：写入后的内容指纹、文件被改 / 被删 / 变成符号链接或目录时不还原并报告、新建文件被编辑后不删除、旧日志无指纹时保持原行为、跳过原因进 `UndoEvent.skip_reasons`、真实 CLI 的 `--undo-last` |
| `tests/test_m6_sandbox_detect.py` | M6-2 沙箱探测与降级骨架：探测永不抛异常、降级不是错误、横幅报告**实际生效**的级别、降级记 `SandboxDegradedEvent`、恢复 / 分叉一致 |
| `tests/test_m6_seatbelt_profile.py` | M6-3 profile 与策略生成（纯函数）：同一策略渲染同一段文本、宪法层同时 deny 读与写、只对根做 `normalize()`、三档对可写根的影响 |
| `tests/test_m6_sandbox_bash.py` | M6-3 `bash` 接线（真实 `sandbox-exec`）：越界做不到且带"无沙箱本来会成功"的反向验证、边界内零打扰、策略只来自判定结论 + `Boundary`、降级时行为与 M5 一致 |
| `tests/test_m6_sandbox_escape.py` | M6-4 逃逸矩阵（真实 Seatbelt，32 格）：凭证族、会话状态、写工作区外、网络、子进程、临时目录、`danger-full-access`、profile 语义（顺序无关）、降级路径永不 skip |
| `tests/test_m6_grants_sandbox.py` | M6-5 授权联动与 read-only 语义：获批值只对本次有效、`grant_hosts` 端到端、read-only 在沙箱可用时零打扰 / 降级时仍 ask、批文件不等于批目录、恢复 / 分叉保持只读强制 |
| `tests/test_m6_hooks.py` | M6-6 钩子契约：注册表校验（空名 / 重名 / 闸门型不能挂在 `after_turn` / **未知 `point`** / **非法 `kind`**——写错就永远不会触发或被静默当成观察型）、失效语义（闸门型拒绝 / 观察型只记日志）、取消透传、三个点在**真实 `run_agent`** 里触发、闸门型无法放宽、钩子决策不进上下文投影 |
| `tests/test_m6_hooks_faults.py` | M6-7 故障注入矩阵（十格，全部真实 `run_agent`）：闸门型抛异常 / 超时 / 返回垃圾一律拒绝且会话继续、观察型失效无害、多钩子顺序与"任一拒绝即拒绝"、**纯 CPU 死循环被超时拦住**、取消透传、并行工具调用互不污染、恢复 / 分叉不重放历史钩子 |
| `tests/test_m6_hooks_loading.py` | M6-7 装载：配置结构错误逐项报错、入口三种形态、装不上的点名报错、配置文件与**入口模块**都必须在工作区之外（拒绝发生在导入之前）、**每钩子 `timeout` 端到端生效**、配置里的闸门型真的能拦、CLI 装载失败退出码 2 |
| `tests/test_m6_fake_mcp.py` | M6-10 假 MCP 服务器（**真实子进程**驱动）：discover 与 legacy 两代流程 / 通知不消耗步骤 / 九种故障各一格 / 两种 JSON-RPC 协议错误 / 剧本往返无损与失配检测 / 形状助手 / 进程内 `serve` |
| `tests/test_m6_mcp_client.py` | M6-11 MCP 客户端内核（**真实子进程**驱动）：`server/discover` → `tools/list`（跟 `nextCursor`）→ `tools/call`、每个请求带 `_meta`、版本不匹配 / legacy 服务器、协议错 / 工具错 / 超时 / 崩溃四类分开、崩溃让在途请求立刻失败、取消优先于超时并发出 `notifications/cancelled`、stdout 垃圾行进 `stray_lines` 不致命、stderr 3000 行不死锁、单行 200k 读得到、关闭幂等 + 孙进程被清、JSON-RPC 坏帧 11 种 |
| `tests/test_m6_review_fixes.py` | **M6-13 收尾审视**（只装这一轮新发现的）：MCP 装载期失败不留残留进程（3 格，含 CLI 与正常退出两条路径）、`--json` 的 stdout 只许有 JSONL、TUI `/fork` 共享 MCP 运行时、`create_agent` 有意不接 MCP、校验器白名单与实现一致（AST 元测试）、守卫条数与 `development.md` 一致、**确定性守卫**（钩子/MCP 矩阵第 10 行）、**降级 skip 纪律**（降级矩阵第 6 行） |
| `tests/test_m6_mcp_tools.py` | M6-12 MCP 工具适配与权限门：命名空间化 / 一次注册 / `allowed_tools` 收窄 / 连接失败不致命 / schema 不支持的关键字装载期报错；默认 opaque 必 ask（含"看起来只读"的反向用例）、映射 `path_args` 后边界内 allow·边界外 ask·**宪法层 deny**；同一条管道（校验 → 判定 → 执行 → 截断 → 记账）、截断 + spill；真实 `run_agent` 端到端；真实 Seatbelt 下服务器进程读不到 `~/.ssh` + 无沙箱时读得到；`child_env` 收窄；`[[mcp]]` 配置解析；恢复 / 分叉工具表一致 |
| `tests/test_m6_skills_experiment.py` | M6-9 实验脚本的契约：四格接线（A/B 有索引 + `load_skill`，C/D 全文进 system section 且无工具）、验证一节进不进上下文由自变量决定、注入形态每请求多付"全文 − 索引"、T3 的技能结果被清扫并重载且活锁命中为 0、格式约束生效、`--json` 可复跑且数字确定 |
| `tests/test_m7_harness.py` | M7-2 测试基座：按 agent 分配剧本的进程内桩（并发归属、交错请求不串号、缓存按 agent 分别模拟、三次可复跑逐字段相同）、树夹具（真实父子指针 / `max_depth` 递减 / 共享日志通过 `validate_log`）、**不靠 sleep 的 AST 守门** |
| `tests/test_m7_agent_tree.py` | M7-3 智能体树：派生 / 深度上限（含显式 spec 不能绕过）/ 跨分支重名拒绝 / 取消令牌 / 派生与回收事件 / 树级快照 / 父取消与异常时子节点回收 / 恢复与分叉回归 |
| `tests/test_m7_inheritance.py` | M7-4 继承：边界收窄器与 `derive_child`（规范化边界、只收窄）、`inherit_spec` / `inherit_budget`（`None` = 沿用父的）、树级预算（以根为准、整棵树账本、触顶取消整棵树）、子预算不进 `session.json`、会话关闭沿树清理、撤销作用域 D18 |
| `tests/test_m7_delegate.py` | M7-5 委派：三段回传（`result` / `evidence` / `changes`，含空段、非零退出 / 超时 bash 依据与嵌套子树汇总）、真实 `run_agent` 端到端、子完整上下文不进父上下文（抓包）、边界更宽被拒（工作区 / 档位 / 主机）、默认写隔离边界（写主工作区被拒、私有目录存在）、深度上限、并行两个子智能体互不污染、父取消停子并回收且不排 inbox、模型栈 `with_agent` 把子重试事件记到子日志、恢复 / 分叉回归、`loop.py` `< 291` |
| `tests/test_m7_inbox.py` | M7-6 收件箱：`drain_steering` 转向插进当前轮且不破坏 `tool_call_id` 配对、模型说完后仍有转向继续同轮、取消优先不吞取消、子返回只进父上下文不进子上下文、`delegate` 已给结果时不重复插消息（含按 `child_id` 匹配截断结果与 `has_pending` 忽略重复）、标记 / 清扫 / 活锁事件带父指针且 `validate_log` 通过、工具事件继承 `parent_id`、恢复 / 分叉回归、`loop.py` `< 291` 与单次调用 |
| `tests/test_m7_write_isolation_private.py` | M7-7 默认档写隔离：私有目录创建 / `0o700` / 非法 id 与符号链接容器拒绝 / 残留清理、收窄器 `write_root`（丢写收窄 / 写整个工作区 / 换容器外都拒，兄弟私有目录允许）、判定器写主工作区 deny（含规则 allow 与 `danger-full-access` 也挡）· 读工作区零打扰 · 无第 2 级沙箱时 `bash` ask、沙箱策略可写根只含私有目录、真实 `run_agent`（子写不了主工作区 + 父反向能写、`changes` 与私有目录逐条一致、bash 产物进清单、父合并后主工作区才变、子系统提示宣告可写目录）、会话关闭清理与孤儿回收、快照 / 撤销 D18（子写可撤、撤根不动子）、恢复 / 分叉回归 |
| `tests/test_m7_write_isolation_worktree.py` | M7-8 工程档写隔离（真实 git 仓库）：worktree 创建（`-b meteor/<id>` 基于 `HEAD`、`.meteor/` 忽略 / 本地 exclude、脏工作区按 D8 拒绝不自动 stash、非 Git / 零 commit 自动降级并记 `degraded` 事件、目标已存在先回收、符号链接容器拒绝、并发创建）、改动清单（`M/A/D` 摘要、排除 `.pytest_cache` / `__pycache__`）、合并（`add -N` → `diff --binary` → 主工作区 `apply`：文本 / 新增 / 删除 / 二进制无损、冲突原子失败不覆盖且保留 worktree、子提交被拒）、边界收窄到 worktree（子判定写主工作区 deny）、真实 `run_agent` 端到端（子在 worktree 改码自测通过、父合并前主工作区不变、父显式 `merge_worktree` 后落地并记 `WorktreeEvent`、冲突返回错误、非 Git 降级告知父、脏工作区拒绝、子系统提示含"不要 git commit"）、清理（放弃 / 会话关闭 / 新会话启动孤儿回收 / `unlock → prune → branch -D` / 符号链接容器不跟随 / 父异常结束丢弃 worktree）、快照 / 撤销按 worktree 实际路径、Seatbelt 下子 `bash` 只写 worktree、回顾修复（混合档位不被 D8 误拒、子目录工作区降级、分支名预检、450 文件补丁分块合并、派生失败回收、`record_event=False`、只读不能合并、只读 + 工程档拒绝、工程档子只能派只读孙）、恢复 / 分叉回归、31 条守卫与 `loop.py` `< 291` |
| `tests/test_m7_recovery_fork.py` | M7-9 恢复与分叉：血缘读取与父链装配（恢复整棵树、直接恢复子智能体、挂到存活的父句柄、`--resume` 按血缘接线）、恢复的根不再“重复结束”历史上的子智能体、分叉复制子事件并重建血缘、只读分叉视图、`ForkPoint` 默认按根的用户消息计数且可锚定到某个智能体、`validate_log` 多智能体加强不变量（非根必须带父指针、单根、父指针一致、无环、深度上限与深度记录一致、turn 嵌套且兄弟 turn 可交错）、旧的单智能体日志与空日志照常恢复、`attach_child` 幂等；对照检查补修：恢复出的非根智能体直接续写由父链托管 turn（`host-…` 边界、正常委派不多出、被取消时也收尾）、`parent=` 时 `handles` 不被覆盖、恢复的子沿用会话预算与父的提示段、`undo_session(agent_id=非根)` 带父指针 |
| `tests/test_m7_tui_skeleton.py` | M7-10 TUI 骨架：事件泵 1000 条不丢不乱序且按批投递、停泵冲刷尾部、跨线程 emit 保序、队列式审批 FIFO / 取消摘除 / 退出拒绝 / 只能收窄目标、挂载时先重放树级快照、按 `agent_id` 分流且保序、审批等待期间泵照常、退出时拒绝待批准、真实 `run_agent` 的 Ctrl-C 协作取消与二次退出、TUI 不装进程信号处理器、TUI 内端到端、无 TTY 在进入 Textual 之前拒绝、前端守卫按 glob 覆盖 `app/tui/**`；对照检查补修：跨线程 emit 的满批按序排队投递、队列式审批器目标无交集按拒绝收尾（fail-closed）、跳过已取消队头、TUI 只装 SIGTERM |
| `tests/test_m7_tui_panels.py` | M7-11 TUI 四件套：树面板按派生刷新（父子与深度）、并发输出按 agent 归类不混、子面板默认折叠 / `Ctrl-O` 展开后可见、等批准时另一个智能体照常推进（`waiting_approval` + `F1` 批准）、`F2` 拒绝记账并继续本轮、跨智能体共享审批锁（队列峰值为 1）、预算仪表与 `budget.py` 投影逐项对账；对照检查补修：等待批准标记随审批事件自身的批次刷新、孤儿句柄不显示树级上限 |
| `tests/test_m7_tui_commands.py` | M7-12 REPL 退役（TUI 侧）：斜杠命令每条一个用例（`/help` `/snapshot` `/sessions` `/fork`（重装模板、新分支写新日志、无 `session_info` 与用法错误的解释）/ `/undo`（还原文件并记 `UndoEvent`、用法错误不退出）/ 未知命令 / `/exit`）、两态 Ctrl-C（先协作取消再强制中断、模型听话时协作取消就够、输入态清空不退出、运行中退出不留悬空 `tool_call_id`）、真实 HTTP 假模型端到端（事件成对、`/snapshot` `/help` Ctrl-C `/exit`）、无 TTY 拒绝启动并指向 `-p`；对照检查补修：连续两行各自提交（`/exit` 不被并进上一行）、多行粘贴保留每一行、轮次运行中拒绝 `/undo` / `/fork`、非 ASCII 数字按用法错误、命令异常写进通知区、切分支后旧分支在途批次按 `epoch` 丢弃、成本上限提示进通知区 |
| `tests/test_m7_tui_pty.py` | 真实伪终端冒烟（**默认跳过**，`METEOR_PTY_SMOKE=1 pdm run pytest -q tests/test_m7_tui_pty.py` 显式执行）：连发两行各自提交、连发含 `/exit` 仍退出、真实一轮 + 输入态 Ctrl-C 清空不退出、运行态 Ctrl-C 协作取消后日志可校验、stdout 不是终端时退出码 2 |
| `tests/test_m7_self_built_tools_l2.py` | M7-13 自造工具 L2：注册表 `remove` / `copy`（移除保序、副本互不影响）、注册期校验（名字形状 / 重名 / 会话内重名 / 不支持的 Schema 关键字 / 未声明占位符 / 非 object Schema / 空说明书 / 上限 20）、两条反向用例（注册不执行命令、多塞 `python` 字段被参数校验挡下）、命令模板渲染（值经 shell 引用、注入不成第二条命令、单花括号字面量、缺省参数空串、非标量可读报错）、作用域沿树（后代可见、兄弟与父不可见）、淘汰（连续 6 轮在 turn 边界摘除 + 事件 + 顺序稳定 + 用过不摘 + 沿子树摘除）、真实 `run_agent` 端到端（注册后的下一次请求就带上新工具并真的执行）、同一条管道（判定 `action=exec`、副作用 `process_spawn`、参数校验拦截）、恢复 / 分叉不带回自造工具；审查后补的回归用例：冻结名单不挡自造工具（真实 `spawn_inherited_child` 端到端）、引号内占位符拒绝与 `$(...)` 反向用例、注册不记副作用、记账看到渲染后的命令、后代同名工具冲突、摘除按对象身份、重建的树共用注册表（wiring 能传播）而作用域仍成立、闸门型钩子仍能拒绝、输出照常截断、取消令牌在执行前拦下 |
| `tests/test_m7_isolation_level3.py` | M7-14 拦截第 3 级**接口**：`SandboxLevel` 含 3、既有提供者级别不变；`probe_isolation`（无候选 / 检测到候选只报告不启用 / `which` 抛异常 / 候选表坏掉都不抛）；降级链 3 → 2 → 1 逐级用例（含提供者不可用、自检炸了、级别不是 3 的提供者都不掀翻启动）；降级留痕（第 1 级照旧、要求第 3 级而拿不到记 `level=2`、第 3 级可用与默认第 2 级都不记）；`readonly_enforced` 在第 3 级与第 2 级一致为真、降级与未接线都为假（降级绝不放宽判定）；横幅如实说明第 3 级尚未实装 / 候选后端点名 / 第 3 级生效文案；`apply_sandbox` 与 `bash` 对第 3 级提供者零特殊分支（包装接缝 + 越界提示照常）、真实 `run_agent` 端到端（接上第 3 级提供者跑一轮 bash，日志可校验、不记降级）；审查后补的回归用例：`KeyboardInterrupt` 照常透传、提供者 `level` / `describe()` 抛异常只降级不掀翻、候选文案随注入的候选表渲染、`wire_sandbox(status, require_isolation=True)` 不再静默忽略、3→1 留痕与 3→2 不放宽判定、未探测与未接线两种文案分得清、`bash` 提示不谎报 Seatbelt |
| `tests/test_m7_delegation_experiment.py` | M7-15 委派成本实验的契约：四格接线（A/B 真的委派、C/D 真的直做；A/D 三段、B/C 只结果）、每个任务都真的派生（`reader` / `fixer` / `worker-a` + `worker-b`）、T2 改动清单非空（子写私有目录、父写工作区）与依据里有退出码 0 的 bash、上下文隔离成立（父末次请求 3 条 vs 直做 11 条；**直做格的 `isolation_ok` 是 `None`**）、每格独立目录、同一格重跑逐字段相同（含并行委派与 D 格干跑）、"先跑 B 再跑 A"与"只跑 A"同数（缓存不跨格泄漏）、同根重跑无残留、**结论方向**（父输入更小、树总量更大、未命中相对多付更多、三段 < 20%）、**守卫不是死代码**（没真委派 / 改动清单为空 / 子内容泄漏都记 ⚠，CLI 返回 1）、未知格与未知任务给可读错误、B 格临时替换的 `format_return` 跑完原样恢复、`--cell` / `--task` / `--all` / `--json` 与未知格被拒 |
| `tests/test_m7_matrices.py` | M7-16 四张矩阵的元测试：解析 `docs/30-guide/testing.md` 的「M7 四张矩阵」表格，核对四张矩阵都在、每张至少 10 格、每格都写了场景与期望、格子编号不重复、**同一矩阵内用例不重复**（跨矩阵允许复用）、每个用例在对应测试文件里真实存在（AST 核对类名与函数名，不导入测试模块）、每张矩阵至少覆盖一条跨智能体 / 队列格子 |
| `tests/test_m7_review_fixes.py` | **M7-16 收尾审视**（只装这一轮新发现的）：事件字典逐个核对 `types.py` 的 `event_type` 都在 `events.md` 里（收尾时漏了 `worktree`）、四篇 M7 ADR 都是「已定稿」且 `decisions/README.md` 的状态列与文件头逐篇一致、七篇被 M7 修订的 ADR 标题下有修订留痕、原理 09 已定稿且 concepts README 无草稿注记、调试指南有委派 / L2 / TUI 三节、配置项参考写明「M7 没有新增配置项」、测试指南有四张矩阵、设计总览的目录树含 M7 模块、docs 里没有指向已删除 `notes/m7/` 的链接 |
| `tests/test_m7_deep_review.py` | **M7 结项后复审**（只装这一轮新发现的）：写原语拒绝判定后被替换的目录链、自造工具的参数值只是数据、可见性以 `bash` 为准与按拥有者淘汰、大小写折叠的同名 id、合并可撤销与非 ASCII 文件名、`.git` 不可写、审批锁不泄漏与无僵尸请求、恢复按派生记录重建子规格、日志伪造检测、第 3 级提供者自证隔离 |
| `tests/test_credentials.py` | **ADR-0027** API Key 与配置档案存储：档案生命周期（首个自动 active、保留未指定字段、删除更新 active）、名称 / 密钥 / base_url 校验、指纹、假钥匙串后端（auto 回退文件并说明原因、显式 keyring 失败不回退、file 不碰钥匙串、`METEOR_KEY_BACKEND` 覆盖）、文件安全（0600、0644 拒绝并提示 `chmod 600`、符号链接拒绝、损坏 TOML、原子写无残留）、密钥不泄漏（repr / 异常消息）、macOS 后端 argv 带 `-T <解释器>` 且密钥不进 argv、`apply_profile` 与 `load_config(profile=...)` 优先级、宪法层保护 `keys.toml`（默认路径、引擎 deny、`wire_permissions` 自定义路径、沙箱策略） |
| `tests/test_keys_cli.py` | **ADR-0027** `meteor keys` 与启动路径：`list` 空 / 脱敏、`set --from-stdin`、非 TTY 要求 `--from-stdin`、空密钥拒绝、`use` 切换与未知档案退出码 2、`remove` 确认 / `--yes`、`async_main(["keys", ...])` 路由、active 档案进入启动配置、`--profile` 临时覆盖不改 active、未知 `--profile` 退出码 2、`--list-sessions` 不读 keys.toml、明文 `config.toml` 与 `--api-key` 警告且不泄漏密钥 |
| `tests/test_m7_tui_keys.py` | **ADR-0027** TUI `/keys` 与热切换：`parse_keys_set` 参数与用法、`/help` 含 `/keys`、`/keys` 列表脱敏、`/keys set` 进入密码捕获态（`password=True`、提交后密钥不进通知区、恢复普通输入框）、Esc / Ctrl-C 取消捕获、`/keys use` 空闲热切换（root 与子节点模型栈替换、旧栈关闭、`spec.model` 更新、子节点保留自己的 recorder）、运行中拒绝、未知档案保持旧栈、删除 active 拒绝 / 删除非 active、`replace_model_stack` 失败保持旧栈 |
| `tests/test_m6_skills.py` | M6-8 技能：格式逐项报错（缺验证一节 / 缺 summary / 头没闭合 / 大小写重名）、目录必须在工作区外（含符号链接与大小写变体）与 `0o700`、索引段**抓包确认**进请求且不含全文、`load_skill` 在真实 `run_agent` 里返回全文并可被标记 / 清扫、不可写三条路（`write_file` / `edit_file` / `bash`，其中 `bash` 那格用 `/tmp` 下的技能目录——pytest 的 `tmp_path` 在可写临时根里会假通过）、**装载之后目录被换成指向工作区的符号链接 / 权限被放宽，运行时仍要拦住**、`[skills]` 配置解析、恢复 / 分叉索引一致、装载失败退出码 2 |

## 前端监听器崩溃不会影响核心

写前端测试时要注意 `EventStream` 的故障隔离语义：监听器抛出的异常**不会**打断主循环，
它会被记入 `stream.listener_errors`，并在原事件之后追加一条 `ErrorEvent` 广播出去。

这意味着在测试里故意让渲染器抛异常时，`run_agent` 仍然正常跑完、日志里的
`tool_call_id` 仍然完整配对——这正是 `tests/test_m1_review_fixes.py` 断言的内容。

## 相关

- [开发指南](development.md)
- [原理 02 · 上下文装配](../10-concepts/02-context-assembly.md)
