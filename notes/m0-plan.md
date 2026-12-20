# M0 施工计划：假模型 + 抓包 + 重放

> 生命周期：M0 阶段结束时删除。结论回写 `docs/30-guide/testing.md`（工具怎么用）
> 与 `docs/10-concepts/02-context-assembly.md`（用 Meteor 自己的抓包替换 Freehand 的例子）。

## 一、目标

**一个不花一分钱、就能看清"模型每一轮收到了什么"的工具。**

为什么它排在所有阶段之前：后面每一步（循环、工具、权限、压缩、重试）都要验证，
而验证 agent 最有效的办法不是看日志，是**看模型实际收到的请求**。
没有这个工具，后面每个阶段都只能靠猜。

## 二、明确不做什么

| 不做 | 理由 |
|---|---|
| agent 循环 | 那是 M1。M0 只造工具，不造被测对象 |
| 规则模式的剧本（按条件匹配回复） | 现在没有第二个使用者；需要时再加（原则 9） |
| 把抓包重放给真实模型 | 需要 API key 和网络；M0 不依赖外部服务 |
| 剧本的图形界面 / Web 界面 | 终端够用 |
| 完整的 token 计数 | 假模型数不准 token；提供估算 + 字段齐全即可 |

## 三、交付物

| 文件 | 职责 |
|---|---|
| `src/meteor/testing/fake_model.py` | 假 Chat Completions 服务器：按剧本回复、录制每个请求 |
| `src/meteor/testing/capture.py` | 读抓包，渲染"X 光片"：模型每一轮看到了什么 |
| `src/meteor/testing/script.py` | 剧本的加载、校验、导出（从抓包反推剧本） |
| `tests/test_fake_model.py` | 假模型自身的测试 |
| `tests/test_capture.py` | X 光渲染与前缀对比的测试 |

**假模型自身的可靠性是第一位的**——它不可靠，后面所有测试都不可靠。

## 四、假模型设计

### 协议

Chat Completions（[ADR-0002](../docs/20-design/decisions/0002-first-model-protocol.md)）。
端点 `POST /v1/chat/completions`；**是否流式由请求里的 `stream` 字段决定**
（这样才忠实于真实 API，M1 的流式循环才能直接测）。

### 剧本格式

一个 JSON 数组，第 N 项对应第 N 个请求。每一项是"回复"或"故障"：

```json
[
  {"type": "reply", "tool_calls": [{"name": "bash", "arguments": {"command": "ls -1"}}]},
  {"type": "reply", "tool_calls": [{"name": "bash", "arguments": {"command": "head -5 notes.md"}}]},
  {"type": "reply", "text": "notes.md 里有 3 行。"}
]
```

故障项（为 M3 的策略故障注入和 M5 的重试测试准备）：

```json
{"type": "fault", "fault": "timeout"}
{"type": "fault", "fault": "http_error", "status": 429, "body": {"error": {"message": "rate limited"}}}
{"type": "fault", "fault": "empty_reply"}
{"type": "fault", "fault": "truncated"}
{"type": "fault", "fault": "malformed_stream"}
```

| 故障 | 模拟什么 | 哪个阶段用 |
|---|---|---|
| `timeout` | 请求挂住不返回 | M5 重试与超时 |
| `http_error` | 429 / 500 / 401 等 | M5 重试与退避 |
| `empty_reply` | 模型返回空内容、也没有工具调用 | M5 空回复重试 |
| `truncated` | `finish_reason = "length"`，工具参数是残缺 JSON | M5 截断保护 |
| `malformed_stream` | SSE 流里混入垃圾 | M5 流式解析容错 |

**剧本耗尽时默认报错**（而不是悄悄返回空回复）——测试应该大声失败。

### 抓包格式

JSONL，一行一个"请求-回复"对，只追加：

```json
{"index": 1, "ts": "2026-12-19T20:00:00Z", "request": {…完整请求体…},
 "reply": {…}, "usage": {…}, "fault": null, "latency_ms": 3}
```

`request` 必须是**收到的原始请求体**，不做任何改写——X 光片的全部价值在于忠实。

### usage 字段

路线图要求记录**缓存拆分**（不考虑缓存计费，成本结论的符号都可能反转）。所以假模型返回的
usage 必须字段齐全：

```json
{"prompt_tokens": 489, "completion_tokens": 34, "total_tokens": 523,
 "prompt_tokens_details": {"cached_tokens": 0},
 "cache_creation_input_tokens": 0}
```

token 数用**估算**（字符数 ÷ 4）并允许剧本覆盖——假模型数不准 token，
但字段齐全能让 harness 的计费逻辑有东西可处理。

### 其他约定

- **端口用 0**（交给操作系统分配），避免测试之间抢端口；
- **序号分配加锁**——并发请求时序号必须与到达顺序一致；
- 启动与停止做成上下文管理器，测试里用 `with` 保证清理。

## 五、X 光渲染设计

`python -m meteor.testing.capture <抓包文件>` 打印四段：

1. **每个请求的概览**：顶层字段、`messages` / `tools` 各有多少；
2. **逐条消息**：序号、角色、类型、长度、前 90 个字符；
3. **前缀对比**：请求 N 的每一项，在请求 N-1 里出现过吗？
   标"旧（前缀，命中缓存）"或"新（本轮追加）"——这是"只追加，不改写"原则的验证器；
4. **token 账本**：每个请求的 prompt / completion / cached tokens，以及各项的估算占比。

## 六、重放设计

M0 没有 harness，所以"重放"定义为两件事：

1. **从抓包导出剧本**（`capture → script.json`）：把每轮的回复抽出来。
   价值：M0 产出的场景可以被 M1 的循环直接复用；
2. **自检**：用导出的剧本重跑一遍抓包里的请求序列，断言回复序列一致。
   证明"抓包 → 剧本 → 请求"的往返没有信息损失。

## 七、步骤顺序

1. `script.py`：剧本加载与校验（纯函数，最容易测）；
2. `fake_model.py`：先做非流式回复 + 抓包，再加流式 SSE，最后加五种故障；
3. `capture.py`：X 光渲染 + 前缀对比；
4. 剧本导出与自检；
5. 一个**临时演示脚本**（放 `notes/`，不进 `src/`）：模拟"发请求 → 收到工具调用 →
   把结果贴回 → 再发"的三步对话，只为产生一份像 harness 那样增长的抓包，
   用来验证 X 光工具。它不是 harness，只是演示。

每一步都先写测试再写实现。

### 进度（2026-12-20）

| 步骤 | 状态 |
|---|---|
| 1 `script.py` | 已完成，17 个测试 |
| 2 非流式回复 + 抓包 | 已完成，19 个测试 |
| 2 流式 SSE | 已完成 |
| 2 五种故障 | 已完成 |
| 3 `capture.py` | 已完成，33 个测试 |
| 4 剧本导出与自检 | 已完成，19 个测试 |
| 5 临时演示脚本 | 已完成 |

## 八、验收标准

1. **能跑**：上面五个文件齐全，`pdm run pytest` 通过；
2. **讲得清**：假模型的用法写进 `docs/30-guide/testing.md`（长期文档，M0 结束时写）；
3. **验证过**：演示脚本产生的抓包，X 光片能看出"前缀稳定""首轮开销在说明书上"
   这两条规律；用 Meteor 自己的抓包替换 `docs/10-concepts/02-context-assembly.md`
   里 Freehand 的例子；
4. **M0 特有**：五种故障各有测试；剧本耗尽会报错；并发请求的序号正确。

## 九、风险与取舍

| 风险 | 应对 |
|---|---|
| 假模型自己不可靠 | 它的测试要比被测代码更严格；每个故障类型都要有测试 |
| SSE chunk 格式写错 | 按 OpenAI 的 chunk 结构写，测试里断言 chunk 序列的形状（`delta.content` / `delta.tool_calls` 的分片） |
| 端口冲突 | 用 0 端口 |
| 演示脚本被误当成产品代码 | 放 `notes/`，文件头写明"临时演示，M0 结束删除" |

## 十、本阶段会产生哪些文档

| 文档 | 位置 | 什么时候写 | 生命周期 |
|---|---|---|---|
| M0 施工计划（本文件） | `notes/m0-plan.md` | 现在 | M0 结束删除 |
| M0 实验记录 | `notes/m0-experiments.md` | 第一次跑演示时 | M0 结束删除（结论回写原理 02） |
| 临时演示脚本 | `notes/m0_demo.py` | 步骤 5 | M0 结束删除 |
| 测试指南 | `docs/30-guide/testing.md` | M0 结束 | **长期**（工具贯穿全程） |
| 调试指南 | `docs/30-guide/debugging.md` | M0 结束 | **长期**（"看模型收到了什么"是通用方法） |
| 原理 02 的抓包例子 | `docs/10-concepts/02-context-assembly.md` | M0 结束回写 | **长期** |

**不写占位页**：上表里"以后写"的文档现在都不创建。
