# M2-1 · 事件编解码对称化

> 生命周期：M2 阶段结束时删除。结论回写 `docs/10-concepts/04-session-log.md`。

## 一、目标

让"写出去"和"读回来"严格对称，且不丢类型。**这是 M2 的地基**——
只有 `to_dict()` 的系统等于只能写不能读，落盘只是单向倾倒。

## 二、为什么放第一步

实测确认了两个缺口：

1. 全仓库只有 `to_dict()`，没有任何 `from_dict`；
2. 序列化已有类型流失：`metadata` 里的 `Path` 变 `str`、`tuple` 变 `list`。

第 2 条不是"不够优雅"：M1 的 `read_file` 正是靠 `metadata["path"]` 给 M4 的活锁检测供路径的，
类型流失会让恢复后的会话带着变形的元数据继续跑。

## 三、明确不做什么

| 不做 | 理由 |
|---|---|
| 给 `BaseEvent` 加 `from_dict` 类方法 | 9 个子类字段各异，统一函数比分派方法更诚实、更易测 |
| 给 `metadata` 之外的内容打类型标签 | 工具结果里的普通字符串/数字不需要，否则日志膨胀且难读 |
| 版本迁移（旧格式 → 新格式） | 格式版本号留给 M2-2 写进日志头；迁移等真有第二个版本时再做 |

## 四、交付物

`src/meteor/types.py` 新增：

- `encode_metadata()` / `decode_metadata()`：`Path` 打 `{"__type__": "path"}`、
  `tuple` 打 `{"__type__": "tuple"}`；`to_dict()` 改走 `encode_metadata`；
- `EVENT_REGISTRY: dict[str, type[BaseEvent]]`：由 `LogEvent` 的 9 个成员按 `event_type` 建立；
- `event_from_dict(row) -> BaseEvent`：按 `type` 分派；未注册类型（含 `text_delta` /
  `reasoning_delta`）抛带类型名的错误；缺必填字段抛带字段名的错误（不是裸 `KeyError`）；
- 私有辅助 `_message_from_dict` / `_tool_result_from_dict` / `_usage_from_dict`；
- `LOG_FORMAT_VERSION = 1`（M2-2 写进日志头用）。

## 五、验收标准

- **往返无损**：对全部 9 种事件 × 各自非平凡字段（推理块带 `opaque`、工具结果带含
  `Path` / `tuple` / `dict` 的 `metadata`、用量带缓存拆分），断言
  `event_from_dict(event.to_dict()) == event`；
- **类型保真**：`metadata["path"]` 读回仍是 `Path`，`metadata["lines"]` 仍是 `tuple`；
- **拒绝未知类型**：`{"type": "text_delta", ...}` 抛带类型名的错误；
- **拒绝缺字段**：少一个必填字段抛带字段名的错误；
- **零回归**：`--json` 模式现有 JSONL 输出行为不变（现有测试全绿）。

## 六、风险与取舍

| 风险 | 应对 |
|---|---|
| 类型标签让日志变难读 | 只对 `metadata` 打标签，且标签形式固定为 `{"__type__": ...}` |
| 标签与真实数据撞名 | 保留 `__type__` 前缀；`decode_metadata` 遇到未知 `__type__` 抛错而非猜测 |
| 新增事件忘记注册 | 写一个测试遍历 `LogEvent` 的全部成员，断言都在 `EVENT_REGISTRY` 里 |
