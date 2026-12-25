# M5-8 · 目录与宪法层修正

> 生命周期：M5 阶段结束时删除。结论回写 `docs/20-design/decisions/0018-permission-and-approval.md`（修订）、
> `docs/20-design/boundary.md` 与 `docs/20-design/overview.md`。

> **状态：已完成**（2026-12-25）。落地：`session.py` 的 `SessionInfo.temp_dir` 改为
> `<state_dir>/tmp/<session_id>/`、新增 `snapshot_dir`（`<state_dir>/snapshots/<session_id>/`）
> 与 `ensure_session_temp_dir`/`ensure_snapshot_dir`、`migrate_legacy_temp_dir`（移动旧
> `<session>/tmp` 文件：不覆盖、不跟随符号链接、子目录保留并警告、结果进恢复 `warnings`）；
> `new_session()` 校验三处目录在工作区外并创建 0o700（已有容器目录不改权限；失败清理不
> 碰失败前已存在的孤儿目录）；`app/permissions.py` 的 `wire_permissions(..., session=...)`
> 把容器日志目录与快照目录接入 `constitutional_extra`（CLI 与 REPL 分叉都传，判定顺序保证
> `danger-full-access` 与规则 allow 都 deny）；恢复/新建/分叉的 spill 来源统一指向新位置，
> 分叉失败清理同时删除 tmp/ 与 snapshots/ 子目录；ADR-0018 已修订、boundary/overview/
> 原理 05/06/调试指南/测试指南/roadmap 回写。专项测试 38 个（`tests/test_m5_dirs.py`）；自查补 `session` 自动补 spill 边界、旧会话恢复按需建目录、
> 旧目录内符号链接不搬移。全套 **1379 passed / 2 skipped**。

## 一、目标

修两处 M4 留下的漂移，为快照/undo 铺路：

1. **spill 目录位置**：ADR-0018 写的是 `$XDG_STATE_HOME/meteor/tmp/<session_id>/`
   且"不复用会话日志目录（宪法层）"；M4 实现把 `tmp/` 放在 `<session>/tmp` 内。
   按 ADR-0018 迁移，**仍算边界内、模型可读**；
2. **宪法层缺口**：`app/permissions.py` 构造引擎时未传 `constitutional_extra`——
   `danger-full-access` 下"改/删会话日志"没有代码级强制。接线：会话日志目录 +
   新增快照目录进宪法层（模型不可读写）。

新增 `$XDG_STATE_HOME/meteor/snapshots/<session_id>/`（`0o700`、在工作区外、**模型不可读写**）。

## 二、依赖

M5-2（事件已就位）。**不依赖**重试线——可与 M5-3/4 并行。

## 三、交付物

- `session.py`：`temp_dir` 改到 `state_dir/tmp/<session_id>`（保留一个兼容旧路径的
  迁移说明）；新增 `snapshot_dir(info)` → `state_dir/snapshots/<session_id>`；
  目录创建 `0o700`；仍拒绝落在工作区内；
- `app/permissions.py`：`PermissionEngine(..., extra_roots=(spill_dir,),
  constitutional_extra=((session_log_dir, "会话日志"), (snapshot_dir, "写前快照")))`；
  `constitutional_extra` 的判定优先级在 `danger-full-access` 下仍然 deny；
- `app/session_wiring.py` / `agent/recovery.py` / `agent/fork.py`：spill 目录指向新位置；
- ADR-0018 修订：在标题下写修订日期和原因（不另起一篇），更新"会话临时目录"一节
  并补"快照目录"；
- 测试：`tests/test_m5_dirs.py`（新位置 + 宪法层 + 旧路径迁移）。

## 四、验收标准

- `danger-full-access` 下写/删会话日志与快照目录仍 `deny`（有 `decide()` 用例）；
- spill 目录仍 `allow`（模型可读完整输出）——M4 截断落盘端到端用例仍过；
- 会话目录仍必须在工作区外；快照目录 `0o700`；
- 旧 `<session>/tmp` 路径有明确迁移/兼容处理（不静默丢文件）；
- 1082+ 零回归；`basedpyright` 0 error / 0 warning。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 迁移破坏 M4 截断落盘用例 | 同步改 `full_output_dir` 来源与测试断言；端到端用例保留 |
| 宪法层把工作区误伤 | `constitutional_extra` 只放会话日志/快照目录，不放工作区 |
| `constitutional_extra` 优先级被规则 allow 绕过 | 判定顺序里宪法层在规则之前（已有实现）；补一条规则 allow 越权反例 |
| 旧会话没有新目录 | 按需创建；读旧路径时给出明确提示 |
