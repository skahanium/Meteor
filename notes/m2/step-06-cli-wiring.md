# M2-6 · CLI 接线与双前端支持

> 生命周期：M2 阶段结束时删除。结论回写 `docs/30-guide/debugging.md` 与 `docs/30-guide/development.md`。

## 一、目标

让恢复和分叉真的能用，且不破坏 M1 的两个前端。

## 二、依赖

M2-4（恢复）+ M2-5（分叉）。

## 三、交付物

- `app/cli.py` 新增参数：`--session <id>`（续写指定会话）、`--resume`（续写最近会话）、
  `--fork-at <N>`（从第 N 条用户消息分叉）、`--list-sessions`（列出并退出）；
- 接线：新建会话 → `FileSessionLog`；`--resume` / `--session` → `restore_agent()`；
  `--fork-at` → `fork_agent()`；
- **REPL 增加 `/sessions` 与 `/fork <N>`**（前端只调公开 API，不读日志内部）；
- `--json` 模式在恢复/分叉时**先输出一条 `session_restored` 事件**
  （带 `session_id` / `restored_events` / `fork_point`），让脚本知道自己在哪条分支上；
- `tests/test_app_cli.py` 扩充。

## 四、验收标准

- `meteor -p "A" --json` 后 `meteor --resume -p "B" --json`：第二次的抓包里带着第一次的历史，
  模型能看到 A；
- `meteor --fork-at 1 -p "C"` 产生的会话不含第一次任务之后的任何事件；
- `--list-sessions` 输出可解析且按时间倒序；
- M1 的单次模式与 JSON 模式行为零回归；
- 架构守卫仍然通过（前端不碰核心私有属性）。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 前端为了会话功能去读日志内部 | `/sessions` 与 `/fork` 只调公开 API；架构守卫测试把关 |
| 恢复后配置丢失（model / workspace） | 从 `session.json` 读回，CLI 参数优先级更高 |
| 新参数破坏 M1 行为 | 新增测试断言单次模式与 JSON 模式零回归 |
