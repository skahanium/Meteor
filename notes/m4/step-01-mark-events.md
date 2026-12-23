# M4-1 · 记账事件：标记与压缩摘要

> 生命周期：M4 阶段结束时删除。结论回写 `docs/40-reference/events.md`
> 与 `docs/20-design/decisions/0008-log-is-source-of-truth.md`。

> **状态：已完成**（2026-12-22）。落地：`types.py` 两个事件 + 3 个解码辅助
> （`_require_path_tuple` / `_require_int` / `_require_int_tuple`）。
> 新增 25 个测试（专项 23 + 样例 2），共 867 passed。
> **反向验证**：注入"标记泄漏进上下文"后测试立刻变红。

## 一、目标

给"标记"和"清扫"各一个可落盘的事件位置。**先有记账，再有机制**——
没有这两个事件，后面的标记器与清扫都无处可写，也无法断言"到底清了什么"。

## 二、依赖

M3-1 的事件编解码（`to_dict` ↔ `event_from_dict`、`EVENT_REGISTRY`）。

## 三、交付物

`src/meteor/types.py` 新增两个**持久化事件**：

- `ContextMarkedEvent`：`target_seq`（被标记的事件序号）/ `kind`
  （`superseded` | `stale` | `duplicate` | `similar`）/ `reason`（可读说明）/
  `paths`（`tuple[Path, ...]`，涉及的路径，供活锁检测）/ `source`
  （`rule` | `model`，**2×2 实验的第二个变量就靠它区分**）；
- `CompactionSummaryEvent`：`swept_seqs`（`tuple[int, ...]`，被清扫的序号）/
  `kept_seqs`（保留的序号）/ `paths`（涉及的路径）/ `reason`（为什么现在扫）/
  `saved_tokens_estimate`（估算省下的 token）。

同时：

- 两者都加入 `LogEvent` 联合类型与 `EVENT_REGISTRY`；
- **`event_from_dict()` 必须为它们各加一个显式解码分支**（M3-1 的教训：
  不加分支会被"未定义字段"检查拒绝，往返测试立刻红）；
- `paths` 是 `tuple[Path, ...]`，**顶层字段没有 `metadata` 的 `__type__` 标签**，
  解码分支必须显式还原成 `Path` 与 `tuple`（M3-1 已有 `_require_str_tuple` 可参考）；
- `LOG_FORMAT_VERSION` **保持 1**（纯增量）。

## 四、验收标准

- **往返无损**：字段全非平凡时 `event_from_dict(e.to_dict()) == e`；
- **类型保真**：`paths` 读回仍是 `tuple[Path, ...]`（不是 `list[str]`）——
  活锁检测要跨平台比较路径，`str` 会出问题；
- **不投影进模型上下文**：装配器只投影 4 类事件，新事件天然被忽略，
  但要用测试锁死（M3-1 已有"审计事件不进上下文"的用例可照抄）；
- **不破坏四条不变量**：`validate_log()` 对含新事件的日志仍返回空列表；
- **标记不改写历史**：写一条标记事件后，原事件序列**逐字不变**
  （用快照断言）——这是 ADR-0014 "标记廉价"的定义；
- 零回归：842 个既有测试全绿。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 忘了加 `event_from_dict` 解码分支 | 验收标准点名；往返测试是 M2 留下的资产 |
| `paths` 读回变 `list[str]` | 解码分支显式还原；往返断言用 `==`（`list != tuple`） |
| 标记事件被当成工具结果参与配对 | `validate_log` 按 `isinstance` 精确匹配，新事件不参与；加一条反例用例 |
| 标记事件太多淹没日志 | 一次标记只写一条；同一目标重复标记时去重 |
