# 测试指南

> 状态：草稿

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

### 五种故障

用来测 harness 的容错。写作 `{"type": "fault", "fault": "<名字>"}`：

| 故障 | 模拟什么 | 哪个阶段用 |
|---|---|---|
| `timeout` | 挂住不回，调用方必须自己超时放弃 | M5 重试与超时 |
| `http_error` | 返回指定状态码（`status`）与响应体（`body`） | M5 重试与退避 |
| `empty_reply` | 200 但内容为空、也没有工具调用 | M5 空回复重试 |
| `truncated` | `finish_reason=length` 且工具参数是残缺 JSON | M5 截断保护 |
| `malformed_stream` | SSE 流里混入非 JSON 的垃圾行 | M5 流式解析容错 |

`empty_reply` 与 `truncated` 会遵循请求的 `stream` 标志（`stream=True` 时走真实 SSE 分片返回），
可直接测试流式循环的空回复重试与截断保护。

**剧本耗尽会返回 500**（`script_exhausted`），而不是悄悄给空回复——测试应该大声失败。

### 假模型保证什么

- **忠实**：抓包里的 `request` 是收到的原始请求体，一个字节都不改；
- **抓包先落账**：回响应之前就记下来，所以调用方读响应出错时也知道发了什么；
- **序号原子分配**：并发请求在锁内递增计数器，绝不会拿到重复步骤，且抓包按序号升序存储；
- **前缀缓存真实模拟**：相邻请求在 `model`、`tools` 与消息前缀逐字不变时，自动把命中的前缀计入
  `prompt_tokens_details.cached_tokens`，新增部分计入 `cache_creation_input_tokens`
  （也可由剧本的 `usage` 字段覆盖）。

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
`stop` 与 `tool_calls` 是推导出来的，不写进剧本；`length` 以及故障参数（`status` / `seconds` / `body`）必须保留。
`roundtrip_check` 会完整核对文本、工具调用（含 `id` / `name` / `arguments`）、`finish_reason` 与故障参数。

**自检的价值**：剧本改了但抓包没重跑（或反之）时，它能报出来。

## 一个真实场景的完整例子

`notes/m0_demo.py`（临时脚本，待 M1 跑通最小循环后由真实 `meteor` 替代并删除）模拟三轮对话
（发请求 → 收到工具调用 → 执行 → 结果贴回 → 再发），产生一份像 harness 那样增长的抓包。跑它：

```bash
pdm run python notes/m0_demo.py
```

它的 X 光片能看出两条规律：

- **前缀稳定**：第三次请求的六项里，前四项是"旧（前缀）"，后两项是"新（本轮追加）"；
- **首轮开销在说明书上**：第一次请求里，工具说明书占 58%，对话只占 42%；
  到第三次请求，说明书占 25%、对话占 75%——**固定成本被摊薄了**。

## 测试的三个层次

| 层 | 测什么 | 要不要模型 |
|---|---|---|
| 纯函数单测 | 剧本解析、X 光渲染、前缀对比 | 不要 |
| 假模型集成测试 | 起服务器、发请求、断言抓包 | 假模型 |
| 真实模型冒烟测试 | 端到端跑通 | 需要 API key，**默认跳过** |

M0 阶段只有前两层。写测试时优先考虑纯函数层——它最快、最稳定。

## 相关

- [开发指南](development.md)
- [原理 02 · 上下文装配](../10-concepts/02-context-assembly.md)
