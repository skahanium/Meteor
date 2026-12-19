# ADR-0002：第一个模型适配器做 Chat Completions

> 状态：已定稿
> 日期：2026-12-19

## 背景

各家模型 API 的协议差别不小：工具调用的格式、流式分片的切法、思考块的表示、
usage 字段的名字都不一样。Meteor 的 `model/` 层只能先实现一家。

## 考虑过的方案

1. **OpenAI Responses API**：Freehand 的默认协议，功能最全。
   但兼容它的第三方服务很少。
2. **Anthropic Messages API**：工具调用和思考块设计得更规整，适合学习。
   但只覆盖 Anthropic 一家。
3. **Chat Completions**：OpenAI 的老协议，被 DeepSeek、Ollama、vLLM、LiteLLM、
   各类中转站广泛兼容。

## 决定

先做 **Chat Completions**。

## 理由

- **覆盖面**：一个适配器同时覆盖"云端 DeepSeek"和"本地 Ollama / llama.cpp"，
  这对"数据不出本机"的长期目标是实打实的便利——本地模型是一等提供者；
- **可测试性**：可以用假模型服务器完全模拟，不依赖任何真实厂商；
- **学习价值不打折**：流式分片、工具调用配对、usage 解析这些核心难点它都有。

## 代价

- Chat Completions 的协议设计不如 Anthropic 的规整（比如工具调用是"在文本里嵌 JSON"的历史包袱）；
- 后续加 Anthropic / Responses 适配器时，会发现 `model/` 层的内部事件类型要再调整——
  因此**内部事件类型要设计得比 Chat Completions 更通用**（这是给未来的自己留的余地）。

## 相关

- [设计总览 · 关键接口](../overview.md)
- [ADR-0003](0003-python-and-dependencies.md)
