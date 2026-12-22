# M2 施工计划：事件日志落盘、恢复与分叉

> 生命周期：M2 阶段结束时删除。结论回写 `docs/10-concepts/04-session-log.md`、
> `docs/20-design/decisions/0008-log-is-source-of-truth.md`、
> `docs/20-design/decisions/0017-session-storage-and-fork.md` 与 `docs/30-guide/debugging.md`。

## 一、目标

**让会话状态能离开进程而不失真**：M1 的 `InMemoryLog` 进程一结束就没了；
M2 让它落盘、可恢复、可分叉，且恢复后的投影与原进程逐字段相同。

验收的最高标准只有一条：**恢复后投影等价**。
跑一个多轮多工具会话 → 落盘 → 新进程读回 → 投影出的 `ModelRequest` 与原进程逐字段相同。
这条成立，"日志是唯一事实来源"（ADR-0008）才不是一句口号。

## 二、明确不做什么

| 不做 | 理由 |
|---|---|
| 日志轮转 / 保留策略 / 压缩 | 只留接口；压缩是 M4，保留策略等真有会话堆积再说 |
| 跨进程并发写同一日志 | 架构上留锁接口；单机单进程是当前唯一真实场景 |
| 凭证落盘 | 宪法层，M1/M3 处理 |
| fork 工作区（ADR-0004 工程档） | M7 |
| 分支树可视化 / 分支索引 | ADR-0017 已定"复制前缀"，不做原文件内分支 |
| TUI 会话树 | M7 换 Textual 时一起做 |

## 三、两条已拍板的决定

见 [ADR-0017](../docs/20-design/decisions/0017-session-storage-and-fork.md)：

1. **存放位置**：`$XDG_STATE_HOME/meteor/sessions/<id>/`（默认 `~/.local/state/meteor/sessions/<id>/`），
   Windows 用 `%LOCALAPPDATA%\meteor\sessions\<id>\`；权限 `0o700`；在工作区之外（宪法层硬约束）。
2. **分叉语义**：复制前缀到新会话目录，原日志一字不动；每个会话文件永远是一条线性历史。
3. **落盘时机**：只在 turn 边界（`TurnFinishedEvent`）同步，不逐条 `fsync`。

## 四、分步施工单

| 步骤 | 内容 | 施工单 | 状态 |
|---|---|---|---|
| M2-0 | 开工前准备（原理 04 + ADR-0017 + 本计划） | 本文件 | 已完成 |
| M2-1 | 事件编解码对称化（`to_dict` ↔ `from_dict`，metadata 类型保真） | [step-01-event-codec.md](m2/step-01-event-codec.md) | **已完成** |
| M2-2 | `FileSessionLog`：append-only JSONL 落盘 | [step-02-file-session-log.md](m2/step-02-file-session-log.md) | **已完成** |
| M2-3 | 会话身份与目录约定（`Session`、`session.json`、路径解析） | [step-03-session-identity.md](m2/step-03-session-identity.md) | **已完成** |
| M2-4 | 恢复：读日志 → 重建句柄 → 投影校验 | [step-04-recovery.md](m2/step-04-recovery.md) | **已完成** |
| M2-5 | 分叉：`ForkView`（只读视图）+ 复制前缀 | [step-05-fork.md](m2/step-05-fork.md) | **已完成** |
| M2-6 | CLI 接线与双前端支持 | [step-06-cli-wiring.md](m2/step-06-cli-wiring.md) | **已完成** |
| M2-7 | 收尾：故障注入、文档回写、清理 | [step-07-closure.md](m2/step-07-closure.md) | 未开始 |

依赖是严格线性的：编解码 → 落盘 → 身份 → 恢复 → 分叉 → 接线。
日志系统的 bug 几乎都出在相邻两层的接缝上，所以不并行。

## 五、施工中已知的五个坑

1. **反序列化悄悄丢类型**：`metadata` 里的 `Path` 变 `str` 后，M4 的活锁检测会把两条不同路径
   当成同一字符串比较。必须在 M2-1 用类型标签锁死，并用 `Path` 专项用例断言。
2. **流式增量写进日志**：`TextDeltaEvent` / `ReasoningDeltaEvent` 不属于 `LogEvent`，
   恢复时读到会重建出碎片消息。`from_dict()` 遇到未注册 `type` 必须报错而非跳过。
3. **尾部半行被当成数据损坏**：末行不完整是崩溃的正常产物，丢弃并告警；
   中间行损坏才是真损坏，必须抛错。
4. **恢复后 `seq` 回退**：重开日志必须从已有最大 `seq` 续接，否则新旧事件撞号。
5. **日志写进工作区**：违反宪法层。用测试断言会话目录不在 `workspace` 之下，别只靠约定。

## 六、阶段完成的判断标准（路线图三问）

1. **它能跑吗？** 全套测试绿灯，`basedpyright` 0 error / 0 warning；
2. **它讲得清吗？** 原理 04 + ADR-0017 + 调试指南齐全，Markdown 0 断链；
3. **它验证了吗？** 真实跑一次"建会话 → 中断 → 恢复 → 分叉"，用 X 光片看过恢复后的请求确实带着完整历史。
