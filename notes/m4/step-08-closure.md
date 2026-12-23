# M4-8 · 收尾：ADR-0014 定稿、故障注入、文档回写与清理

> 生命周期：M4 阶段结束时删除（本文件与整个 `notes/m4/` 一起）。

## 一、目标

按路线图三问结项 M4，并完成 ADR-0014 的**定稿**——它是 M4 最重要的产出。

## 二、依赖

M4-1 ~ M4-7 全部完成。

## 三、交付物

### 1. ADR-0014 定稿

- 状态从 `待定` 改成 `已定稿`；
- "由谁做"写明结论、**证据**（2×2 实验的具体数字）、**代价**与**推翻条件**；
- 逐项标注数据是"估算"还是"实测"（假模型是估算，DeepSeek 是实测）；
- 若结论是"模型自管"，要写明它与 ADR-0006 边界内信任的关系；
  若是"框架做"，要写明为什么这是有理由的例外（ADR-0014 的立场 B）。

### 2. 故障注入矩阵（每格一个独立用例）

| 注入点 | 断言 |
|---|---|
| 标记器对畸形 `metadata`（`path` 不是 `Path`） | 不崩，标记跳过并记警告 |
| 租金账本状态丢失后重放日志 | 账本与之前相同 |
| 清扫时遇到悬空 `tool_call_id` | 成对跳过，投影后 `validate_log` 干净 |
| 活锁检测遇到压缩事件里的空 `paths` | 不误报 |
| 投影遇到空日志 / 只有标记事件 | 返回合法请求，不崩 |
| 压缩决策依赖当前时间（故意注入） | 往返等价测试变红（确定性守卫） |

### 3. 文档回写

- `docs/20-design/decisions/0014-context-edit-scheduling.md`：定稿；
- `docs/10-concepts/02-context-assembly.md`：补"压缩机制"一节
  （标记与清扫分开、租金 vs 买断、活锁检测），并更新说明书成本的实测数字；
- `docs/10-concepts/03-tools.md`：补截断策略；
- `docs/40-reference/events.md`：补两个新事件；
- `docs/30-guide/debugging.md`：补"怎么查压缩问题"
  （看标记事件、看压缩摘要、看租金账本、看活锁提示）；
- `docs/00-why/glossary.md`：补 标记 / 清扫 / 租金 / 买断 / 活锁 / 前缀稳定 等词条；
- `docs/20-design/overview.md`：模块表与目录补 `context/marks.py`、
  `context/sweep.py`、`context/livelock.py`；
- `docs/90-roadmap.md`：标 M4 完成并记录交付清单；
- 若改了架构图，跑 `pdm run python docs/30-guide/check_svg.py`。

### 4. 清理

删除 `notes/m4-plan.md` 与整个 `notes/m4/`，更新 `notes/README.md`。

## 四、验收标准（路线图三问）

1. **它能跑吗？** 全套测试绿灯，`basedpyright` 0 error / 0 warning，
   `loop.py` 仍 ≤ 300 行，架构守卫含 `context/` 的新规则；
2. **它讲得清吗？** **ADR-0014 已定稿**（不再是待定）+ 原理 02 补压缩机制，
   Markdown 0 断链；
3. **它验证了吗？** 2×2 实验跑完且结论写进 ADR；用 X 光片看过一次真实清扫前后的
   请求差异；活锁场景实测不发散。
