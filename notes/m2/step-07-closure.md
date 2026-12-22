# M2-7 · 收尾：故障注入、文档回写与清理

> 生命周期：M2 阶段结束时删除（本文件与整个 `notes/m2/` 一起）。

## 一、目标

按路线图三问结项 M2。

## 二、交付物

**故障注入测试**（各有断言）：

- 写入中途进程被杀（模拟尾部半行）；
- 磁盘只读（日志目录不可写）；
- 日志文件被截断（中间行不完整）；
- 格式版本不匹配（`version: 99`）；
- `session.json` 缺失或损坏。

**回写长期文档**：

- `docs/30-guide/debugging.md`：补"怎么查恢复问题"（看 `validate_log` 报告、看 `warnings`）；
- `docs/20-design/overview.md`：更新模块表与目录（新增 `session.py`、`context/recovery.py`、`context/fork.py`）；
- `docs/20-design/boundary.md`：补会话日志的实际存放位置（宪法层落到具体路径）；
- `docs/90-roadmap.md`：标 M2 完成并记录交付清单。

**清理**：

- 删除 `notes/m2-plan.md` 与整个 `notes/m2/`；
- 删除 `notes/research-notes.md`（M1 前已标注"M2 整理时可删"），更新 `notes/README.md`。

## 三、验收标准（路线图三问）

1. **它能跑吗？** 全套测试绿灯，`basedpyright` 0 error / 0 warning；
2. **它讲得清吗？** 原理 04 + ADR-0017 + 调试指南齐全，Markdown 0 断链；
3. **它验证了吗？** 真实跑一次"建会话 → 中断 → 恢复 → 分叉"，
   用 X 光片看过恢复后的请求确实带着完整历史。
