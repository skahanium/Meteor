# M3-3 · 管道接入判定，失效即拒绝

> 生命周期：M3 阶段结束时删除。结论回写 `docs/10-concepts/05-permissions.md`（新建）与
> `docs/30-guide/debugging.md`。

> **状态：已完成**（2026-12-22）。落地：`tools/base.py` 加 `ToolAccess` / `Tool` 构造期校验 /
> `ToolContext` 四个带默认值字段；`pipeline.py` 第 4 步实现判定与失效即拒绝；
> `agent/handle.py` 加可选 `engine`，`loop.py` 只加传参（280 → 283 行）。
> 38 个测试（管道层 31 + 循环层 7）。**反向验证**：把失效处理改成静默放行后
> 4 个测试立刻变红（含 `bad.calls == 1`），还原后全绿。
> 死循环判定器改用带停止开关的忙等——真死循环的线程无法强杀，会拖垮 pytest 进程。

## 一、目标

把 `pipeline.py` 第 4 步的注释换成真代码，并兑现 ADR-0006 最硬的一条：
**判定崩溃 / 超时 / 返回垃圾，一律拒绝该次操作，会话继续不卡死。**

## 二、依赖

M3-1（记账事件）+ M3-2（判定器）。

## 三、交付物

### 1. `src/meteor/tools/base.py`

- `ToolAccess(action, path_args=(), opaque=False)`：工具**声明**自己碰什么（哪个参数是路径、
  是读还是写），不做任何判断；
- `Tool` 增加 `access: ToolAccess | None = None`（带默认值，不破坏现有构造）；
- `ToolContext` 增加三个**带默认值**的字段：`boundary: Boundary | None = None`、
  `grants: GrantSet | None = None`、`record: Callable[[BaseEvent], BaseEvent] | None = None`。
  已核对现有构造点：`loop.py` 1 处 + 5 个测试文件各 1 处，全部用关键字参数
  `agent_id` / `workspace` / `cancel`，**加带默认值的字段它们一行都不用改**。

### 2. `src/meteor/tools/pipeline.py` 第 4 步

1. 由 `tool.access` + 已校验参数构造 `AccessRequest`；`access is None` 或 `opaque=True` 时
   按"无法静态解析"处理（`bash` 走 M3-7 的二段式；未声明的工具默认 **ask**，不默认放行）；
2. **判定在进程内执行并真的能超时**（D7）：判定器是同步纯函数，
   直接 `await` 它 `asyncio.wait_for` **拦不住纯 CPU 死循环**——超时永不触发，
   ADR-0006 的"超时即拒绝"就成了空话。做法：
   `asyncio.wait_for(asyncio.to_thread(engine.decide, request), timeout=5.0)`。
   线程无法强杀，但判定器无 I/O、规则在构造期已读完，超时后**放弃结果并拒绝**；
   顺带好处：判定不再阻塞事件循环，同批其他工具照常跑。
   **超时值必须是参数**，测试用 0.05 秒而不是真睡 5 秒；
3. 三种失效**统一转成拒绝**：抛异常 / 超时 / 返回值不是 `Decision` 或 verdict 不在三个合法值里
   ——写一条 `PermissionDecisionEvent(verdict="error")`，返回 `is_error=True` 的
   `ToolResultBlock`，文案写明"检查失败，操作未执行：<原因>。这不是你的错，换一种做法或告知用户。"
   **绝不向上抛异常**；
4. `deny` → 同样返回错误结果块，文案带规则理由与"仅本次"；
5. `allow` → 继续执行；判定用**规范化后的路径**，工具不得自己再解析一次；
6. 无论哪种结论都写一条判定事件（记账四项里的"调用次数"与"结论"）。
   写事件走 `ctx.record`；**`ctx.record is None` 时静默跳过**——管道在单元测试里没有句柄，
   不能因此崩掉（现有管道测试直接调 `execute_tool_call`，不经过循环）。

### 3. `src/meteor/agent/loop.py`

**只加构造 `ToolContext` 时传 `boundary` / `record` 约 2 行**。
判定、拒绝、失效分支全部不在循环里——原则 1 的 300 行红线只剩 20 行余量。

### 4. 明确不做什么

| 不做 | 理由 |
|---|---|
| 在循环里处理拒绝 / 审批等待 | 原则 1；拒绝走"返回错误结果块"这条路，循环本来就会记账 |
| 把判定结果写进 `ToolResultEvent` | 判定结论有专门的事件（M3-1），不塞进工具结果 |
| 给管道加"权限模式"开关绕过判定 | `danger-full-access` 也只是放宽路径判定，宪法层与失效即拒绝永远在 |

## 四、验收标准

- **故障注入三件套**（最高验收标准 1）：判定器抛异常、判定器返回垃圾（`None` / `dict` /
  未知 verdict）、判定器挂起超过超时——三种情况下断言：
  （a）工具的 `execute` **一次都没被调用**（用计数器断言），（b）会话这一轮正常收尾、
  `TurnFinishedEvent` 存在，`tool_call_id` 零悬空，（c）日志里有 `verdict="error"` 的判定事件；
- **超时是真的超时**：用 0.05 秒超时参数测，断言整个调用在远小于 1 秒内返回（不真睡 5 秒）；
- 边界内操作**零审批、零拒绝**（最高验收标准 2）；
- 拒绝不打断同批其他工具：一批 3 个工具，第 2 个被拒，第 1、3 个照常执行并按原序记账；
- `read_file` 读工作区外路径 → `ask`（M3-4 接上人之后才弹；此刻先返回拒绝并标记待审批）；
- **判定器死循环**（`while True: pass`）→ 0.05 秒超时后拒绝、会话继续、同批其他工具不受影响；
- `ctx.record is None` 时管道不崩（现有管道单测的形态）；
- `loop.py` 行数 ≤ 300；架构守卫通过；547 个既有测试零回归。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 失效处理写成 `except: pass` 放行 | 故障注入测试用"工具是否被执行"断言，放行会立刻红 |
| 拒绝时抛异常打断循环、留下悬空 `tool_call_id` | 拒绝只有一条路：返回错误结果块；测试断言配对完整 |
| 5 秒超时误伤正常判定 | 判定是同步纯计算，5 秒远超需要；超时值做成参数便于实测 |
| 以为 `wait_for` 能中断纯 CPU 判定 | 必须 `to_thread` + `wait_for`（D7）；用死循环判定器做用例断言 |
| 超时后线程仍在跑、写坏状态 | 判定器无 I/O、无全局状态，放弃结果即可；构造期读完规则后不再碰文件 |
| 未声明 `access` 的工具被默认放行 | 默认 ask/deny，绝不默认 allow——"不知道要碰什么"不等于"可以碰" |
| `ToolContext` 加字段破坏现有 6 处构造点 | 全部带默认值；`tests/test_tool_pipeline.py` 的 `make_ctx` 不改也能过 |
| 管道单测里 `ctx.record is None` 触发 NPE | 显式判空跳过，不静默吞异常 |
