# ADR-0002：第一个模型适配器做 Chat Completions（以 DeepSeek 为主，暂不做本地模型适配）

> 状态：已定稿
> 日期：2026-12-19（2026-12-21 修订：明确以 DeepSeek 为首个真实后端、暂缓本地模型适配，并补充 2026 推理模型与缓存抽象要求）

## 背景

各家模型 API 的协议差别不小：工具调用的格式、流式分片的切法、思考块的表示、
usage 字段的名字都不一样。Meteor 的 `model/` 层只能先实现一家。

## 考虑过的方案

1. **OpenAI Responses API**：Freehand 的默认协议，功能最全。
   但兼容它的第三方服务较少。
2. **Anthropic Messages API**：工具调用和思考块设计得更规整，适合学习。
   但只覆盖 Anthropic 一家。
3. **Chat Completions**：OpenAI 的通用协议，DeepSeek 等主流兼容端点直接支持。

## 决定

先做 **Chat Completions**，首个真实联调后端定为 **DeepSeek**；
**本地模型（Ollama / llama.cpp / vLLM）的适配与兼容特例暂时放弃**，
保留 `ModelProvider` 接口，等主线跑通后按需再接。

### 内部抽象必须兼容的 2026 模型特性

虽然首个外部协议是 Chat Completions，但 `types.py`、`log.py` 与 `model/` 的内部抽象
从第一天起就要覆盖 2026 推理模型和缓存经济学的核心要素，避免 M2/M4 返工：

1. **推理块（`ReasoningBlock`）是一等公民**：
   - 内部消息内容采用有序块模型（`TextBlock | ReasoningBlock | ToolCallBlock | ToolResultBlock`）；
   - `ReasoningBlock` 保存文本与可选的不透明元数据/签名字段；
   - DeepSeek 适配器解析并回传 `reasoning_content`；
   - 上下文投影默认遵守"同一轮（turn）多步工具调用间保留推理块，跨轮可剥离"的规则，兼顾正确性与 token 成本。
2. **缓存亲和与显式缓存拆分**：
   - `ModelRequest` 携带可选 `cache_key`（会话/智能体亲和标识）和 `cache_breakpoints`（为未来接入 Anthropic 等显式断点厂商留位）；
   - 适配器统一把 DeepSeek 的 `prompt_cache_hit_tokens` / `prompt_cache_miss_tokens`
     以及标准 `prompt_tokens_details.cached_tokens` 归一化到内部 `Usage` 结构；
     **口径（M5-5 核实）**：DeepSeek 的 `prompt_cache_miss_tokens` 是"未命中缓存"
     （计入 `uncached_tokens = prompt_tokens - cached_tokens`），不是"缓存创建"，
     不映射到 `cache_creation_tokens`（后者只认 `cache_creation_input_tokens`）。
3. **Harness 提示角色由适配器映射**：
   - 日志内部统一记为 `role="harness"`（如仪表盘、活锁提醒）；
   - 适配器按后端支持情况稳定映射（如 `developer` 或带 `[harness]` 前缀的 `user`），
     且映射规则在会话内保持不变，避免破坏前缀缓存。
4. **回环地址绕过系统代理**：
   - `model/` 层的 HTTP 客户端访问本机回环地址（如 `FakeModel` 的 `127.0.0.1` / `localhost`）时
     必须显式禁用环境代理（`trust_env=False`），避免本机测试或本地端点被系统代理劫持或卡死。

## 理由

- **聚焦学习主线**：DeepSeek 推理能力强、具备原生前缀缓存计费与 `reasoning_content` 推理块，
  一次就能把"边界内完全信任（需要强模型）""前缀缓存经济学""推理块多步回传"三个核心主题全验透；
- **避免弱模型兼容泥潭**：暂缓本地小模型适配，省掉大量针对老模型工具调用畸形、角色不兼容的兜底代码，
  等核心 harness 稳定后再决定是否接入；
- **可测试性**：用 M0 的 `FakeModel` 即可完全模拟流式、工具调用、缓存拆分与各类故障注入，不花一分钱。

## 代价

- Chat Completions 的协议设计不如 Anthropic 规整（工具参数是嵌套 JSON 字符串、推理块为扩展字段）；
- 暂缓本地模型后，"数据不出本机"在现阶段指"除你配置的模型端点外不连任何主机、无遥测、日志与凭证留本机"；
  真正的零外发需等将来接入本地模型提供者后达成；
- 后续接入 Anthropic / Responses 适配器时，仍可能微调内部事件类型，但内容块和缓存字段的主骨架无需推翻。

## 相关

- [设计总览 · 关键接口](../overview.md)
- [ADR-0003](0003-python-and-dependencies.md)
- [ADR-0006 边界内完全信任模型](0006-trust-boundary.md)
