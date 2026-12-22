# M2-2 · FileSessionLog：append-only JSONL 落盘

> 生命周期：M2 阶段结束时删除。结论回写 `docs/10-concepts/04-session-log.md`。

## 一、目标

把事件真的写到磁盘，且写坏时能读回来。

## 二、依赖

M2-1 的 `event_from_dict` 与 `LOG_FORMAT_VERSION`。

## 三、明确不做什么

| 不做 | 理由 |
|---|---|
| 逐条 `fsync` | ADR-0017 已定：只在 turn 边界同步 |
| 日志轮转 / 压缩 | 只留接口 |
| 跨进程写锁 | 架构上留锁接口，当前单机单进程是唯一真实场景 |

## 四、交付物

`src/meteor/context/log.py` 新增 `FileSessionLog`，实现与 `InMemoryLog` 完全相同的 `EventLog` 协议：

- 首行格式头 `{"__meteor__": "log_header", "version": 1, "created": ...}`，
  不属于事件序列，`all_events()` / `events_for()` 跳过它；
- `append()`：分配 `seq` → `json.dumps(..., ensure_ascii=False)` → 写一行；
  遇到 `TurnFinishedEvent` 时 `flush()` + `fsync()`；
- `all_events()` / `events_for()`：读全文件 → `event_from_dict()` → 按 `seq` 排序；
- **尾部半行容错**：末行解析失败时丢弃该行并记入 `self.warnings`（不抛异常）——
  那次 `append()` 本就没返回给调用方；
- **中间行损坏必须抛错**：静默跳过等于伪造历史；
- `seq` 续接：重开已有日志时从最大 `seq` 继续分配，绝不回退或重复；
- `warnings: list[str]`：只增不减，供排障读取。

## 五、验收标准

- **与 `InMemoryLog` 行为等价**：同一批事件，两种实现投影出的 `ModelRequest` 逐字段相同
  ——**用同一个测试参数化跑两种实现**，这是防漂移的关键；
- 重开日志后续写，`seq` 连续且唯一；
- 尾部半行被丢弃且 `warnings` 有记录；中间行损坏抛错；
- 格式头存在且被 `all_events()` 忽略；
- 格式版本不匹配（`version: 99`）时抛清晰错误；
- 多线程并发追加：每行都是完整 JSON、`seq` 无重复。

## 六、风险与取舍

| 风险 | 应对 |
|---|---|
| 两种实现行为漂移 | 参数化测试同时跑两种实现，任何差异立刻暴露 |
| 半行与真损坏混淆 | 严格区分"末行"与"中间行"；前者丢弃告警，后者抛错 |
| 写入中途崩溃 | turn 边界同步 + 半行容错，丢失范围不超过当前未完成的一轮 |
