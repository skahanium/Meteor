# M5-9 · 写前快照

> 生命周期：M5 阶段结束时删除。结论回写 `docs/20-design/decisions/0020-snapshot-and-undo.md` 与
> `docs/10-concepts/06-reliability.md`。

> **状态：已完成**（2026-12-25）。落地：`tools/snapshot.py` 的 `SnapshotStore(root)`
> （`capture` 逐字节复制前像 / 不存在记 `existed=False`、`restore` 原子写回、`exists`、
> `original_path`、`discard` 失败回滚；ref 由 `tool_call_id + 路径` 哈希生成且唯一；
> `manifest.jsonl` 记录映射；根目录 0o700；拒绝符号链接/目录目标与非法 ref）；
> `write_file.py` / `edit_file.py` 在原子替换前捕获、失败/取消时回滚快照并保持目标不变
> （快照失败拒绝写，返回 `snapshot_failed`）；metadata 增 `snapshot_ref` / `existed`，
> `edit_file` 补齐 `created=False`；`tools/pipeline.py` 注入 `tool_call_id`，
> `_record_side_effect` 只在 metadata 含完整有效快照信息时先记 `SnapshotEvent` 再记
> `SideEffectEvent(reversible=True, snapshot_ref=...)`，`bash` 与无快照写仍为 `False`；
> `AgentHandle.snapshot_store` 由新建/恢复/分叉注入（分叉视图为 None）；loop 传递
> `snapshot_store`（271 行）。专项测试 37 个（`tests/test_snapshot.py`）；
> 全套 **1416 passed / 2 skipped**，`basedpyright` 0 error / 0 warning。

## 一、目标

给 `write_file` / `edit_file` 在**原子替换之前**存一份**写前文件快照**（前像），
让 `SideEffectEvent.reversible` 从此有依据地为 `True`，并带上 `snapshot_ref`。
快照目录在宪法层（模型不可读写），undo 是 harness 行为。

## 二、依赖

M5-2（`SnapshotEvent` / `SideEffectEvent.snapshot_ref`）、M5-8（快照目录 + 宪法层）。
**不依赖** M5-10——快照先落地，undo 只消费它。

## 三、交付物

- `src/meteor/tools/snapshot.py`：`SnapshotStore(root)`：
  - `capture(target, tool_call_id) -> SnapshotRef(ref, existed, bytes_before)`：
    文件存在 → 逐字节复制到快照目录；不存在 → 记 `existed=False`（无需存内容）；
    文件名按 `tool_call_id + 路径哈希` 生成并带一个 `manifest.jsonl` 记录映射；
  - `restore(ref) -> SnapshotRef` / `exists(ref)`；
  - 目录 `0o700`；**不碰工作区之外的目标**（只对判定过的 `resolved_paths` 调用）；
- `tools/write_file.py` / `tools/edit_file.py`：原子替换前 `capture(...)`；
  metadata 增 `snapshot_ref` / `existed`（`edit_file` 补齐 `created` 形状）；
  取消/失败时目标不变且不留半截快照（临时文件安全删除）；
- `tools/pipeline.py`：`_record_side_effect` 读 metadata 的 `snapshot_ref`：
  有快照才 `reversible=True` 并写 `snapshot_ref`；无快照仍如实 `False`；
- `AgentHandle` 增 `snapshot_store: SnapshotStore | None`（由接线处注入快照目录）；
- 测试：`tests/test_snapshot.py`。

## 四、验收标准

- 快照与原文件**逐字节相同**（含二进制拒绝前不拍、空文件、覆盖写、编辑）；
- "文件原先不存在"时 `existed=False`、无需前像；
- 写失败/取消时目标不变、`SnapshotStore` 不留半截文件；
- 模型读快照路径被宪法层 `deny`；`SideEffectEvent.reversible` 有快照才 `True`；
- 无 `SnapshotStore` 时行为与 M4 一致（`reversible` 仍 `False`，零回归）；
- 1082+ 零回归；`basedpyright` 0 error / 0 warning。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 快照写失败导致写操作失败 | 快照失败时**拒绝写**（宁可报错也不写不可逆）；或按决策记 `reversible=False`——取"拒绝写"更安全，写进 ADR |
| 大文件复制开销 | 单文件上限 `MAX_WRITE_BYTES`（2MB）已有；超限拒绝写入；文档写明成本 |
| 快照泄露敏感内容 | 快照目录 `0o700`、在工作区外、宪法层不可读；文档写明 |
| TOCTOU（判定后路径被换） | 复用 `resolve_write_target` 的规范化路径，不在快照里二次解析 |
