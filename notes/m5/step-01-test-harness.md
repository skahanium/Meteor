# M5-1 · 可靠性测试基座：假模型新故障与错误契约

> 生命周期：M5 阶段结束时删除。结论回写 `docs/30-guide/testing.md` 与 `docs/40-reference/events.md`。

> **状态：已完成**（2026-12-24，同日审查修复）。落地：`script.py` 九种故障 + `FaultStep.times/headers/tool_name/arguments_raw`
> 与往返 + 构造期/解析期严格校验；`fake_model.py` 四种新故障（`stream_cut` / `empty_stream` / `connection_reset` / `retry_after`）、
> `malformed_stream` 遵守 `stream`、`truncated` 可配；`ModelHTTPError.headers` 保留原始响应头并新增
> 大小写不敏感的 `header()`；错误响应体读取失败仍归口 `ModelHTTPError`。
> 审查修复：显式 `status` 不再被 `retry_after` 静默改写、`FaultStep` 校验故障名与 headers/status、
> 解析错误带项号。`tests/test_m5_faults.py` 25 个用例，全套 1141 passed / 2 skipped。

## 一、目标

先有可复现的故障，才谈得上重试、降级、预算与中断的验收。补齐假模型与模型层的
**故障注入能力**：`timeout` / `http_error` / `empty_reply` / `truncated` /
`malformed_stream` 之外，再加流中断、空流、断连、429+`Retry-After`，并让错误对象
保留响应头（目前 `ModelHTTPError` 丢弃 headers，拿不到 `Retry-After`）。

## 二、依赖

M5-0（施工单）。**不依赖**重试实现——本步只造故障与错误契约，不写重试策略。

## 三、交付物

- `src/meteor/testing/script.py`：
  - `FAULTS` 增 `stream_cut`（流提前结束：有 `finish_reason` 无 `[DONE]` 或反过来）、
    `empty_stream`（零 chunk）、`connection_reset`（发一半直接断连接）、
    `retry_after`（429 + `Retry-After` 响应头）；
  - `FaultStep` 增 `times: int = 1`（同一故障连续 N 次后恢复）与 `headers: dict | None`；
  - `parse_script` / `export_script` 往返无损；
- `src/meteor/testing/fake_model.py`：实现四种新故障；`malformed_stream` 遵守请求的
  `stream` 标志；`truncated` 的工具名/参数可配（默认保持原样）；故障也抓包；
- `src/meteor/model/base.py`：`ModelHTTPError` 增 `headers: dict[str, str] = {}`；
- `src/meteor/model/chat_completions.py`：抛 `ModelHTTPError` 时带上响应头；
  补 `chat_completions.py:448/449`（零 chunk / 提前结束）两条分支用例；
- 测试：`tests/test_fake_model_stream.py` 或新 `tests/test_m5_faults.py` 每个新故障
  一个独立用例；错误头往返用例；`malformed_stream` 在 `stream=False` 下的行为用例。

## 四、验收标准

- 四种新故障各有一个独立用例，且**都能在真实 `ChatCompletionsProvider` 下复现**；
- `times` 能模拟"前 N 次失败后成功"（重试测试的现成素材）；
- `ModelHTTPError.headers` 能取到 `Retry-After`，`to_dict` 往返不丢；
- `malformed_stream` 在非流式请求下的行为明确且有测试；
- 1082 基线零回归；`basedpyright` 0 error / 0 warning。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 新故障破坏既有抓包/往返测试 | 故障字段全带默认值；`export_script`/`roundtrip_check` 同步 |
| `stream_cut` 难以稳定复现 | 用假模型流式分片路径直接控制截断点，不依赖计时 |
| `connection_reset` 在 Windows 行为不同 | 只断言抛 `ModelConnectionError`，不绑定底层异常细节 |
| 头部字段把 `ModelHTTPError` 签名变了 | 带默认值，既有调用零改动 |
