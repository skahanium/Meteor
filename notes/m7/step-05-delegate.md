# M7-5 · 委派工具与回传格式

> 生命周期：M7 阶段结束时删除。结论回写 `docs/20-design/decisions/0023-agent-tree-and-delegation.md`、`docs/20-design/decisions/0016-core-tool-surface.md`（第四个核心原语）、`docs/10-concepts/03-tools.md`、`docs/10-concepts/09-multi-agent.md`。

> **状态：** 完成

> **落地：**
> - `src/meteor/agent/delegate.py`（新建，448 行）：`make_delegate_tool` / `DELEGATE_DESCRIPTION` /
>   `DELEGATE_SCHEMA` / `collect_evidence` / `collect_changes` / `format_return` / `MAX_EVIDENCE_ITEMS=12`；
> - `src/meteor/tools/__init__.py`：`create_builtin_registry(extra_tools=…)` 把扩展工具追加在
>   内置原语**之后**（默认 6 个原语顺序不变；`delegate` 固定为第 7 个）；
> - `src/meteor/app/tool_wiring.py`（新建）：`default_tool_registry()` = 内置原语 + `delegate`；
>   `app/cli.py` 的 `create_agent` 与 `_startup_for` 改走它；
> - `src/meteor/tools/base.py`：`ToolContext.agent`（运行期句柄，`Any`，工具层不反向依赖 `agent/`）；
>   `agent/loop.py` 在 `ToolContext(...)` 里加一个 `agent=agent` 参数（**不增行**）；
> - `src/meteor/agent/inheritance.py`（从 `app/inheritance.py` 迁入核心实现，见下）；
>   `agent/inheritance.py::spawn_inherited_child` 经 duck typing 调 `parent.model.with_agent(child)`
>   给子智能体一份独立事件绑定的模型栈视图（`build_model_stack` 的栈按子 recorder 重建
>   重试 / 降级包装链）；`app/model_wiring.py::ModelStack.with_agent`；
> - `src/meteor/agent/handle.py` + `agent/steering.py`：`deliver_child_return` 把子返回排进父 inbox；
> - `tests/test_m7_delegate.py`（29 个用例，11 个测试类）。
>
> **新增测试数与文件：** 29 个用例 / 1 个文件；零回归：**2277 passed / 3 skipped**
> （M7-4 后 2222 + M7-5 29 格 + M7-6 25 格 + 1 条新守卫 = 2277）；`basedpyright` 0/0；守卫 **29 条**全过
> （新增 `test_delegate_and_steering_stay_in_agent_layer_and_use_the_right_seams`）；
> `loop.py` **289 行**（M7-5 本身未动循环；M7-6 的 `drain_steering` 调用 +2 行后仍 < 291）。
>
> **与施工单不同需要说明的地方：**
> 1. **继承核心迁到 `agent/inheritance.py`**：`delegate` 在 `agent/` 里不能导入 `app/`
>    （守卫），所以 M7-4 的实现从 `app/inheritance.py` 移到 `agent/inheritance.py`；
>    `app/inheritance.py` 保留公开导出，引擎派生仍走 `wire_child_permissions`。
> 2. **默认最窄边界**：`spec` 不给 `boundary` 时子智能体取默认档写隔离（M7-7 起：读工作区、
>    只写 `.meteor/agents/<agent_id>/`；父为只读档时保持只读），无主机白名单；
>    显式给的边界由 `spawn_inherited_child` 按 M7-4 收窄器校验，更宽返回可读错误结果
>    （不派生子节点）。
> 3. **`spec` 参数形状**：`delegate(spec, task)` 的 `spec` 是对象（`name` 必填；
>    `boundary` / `allowed_tools` / `budget` / `max_depth` 可选），不是字符串；
>    `boundary.workspace` 可给相对父工作区的路径。
> 4. **关键依据口径**：从子智能体工具结果汇总——`read_file`（只取成功读取：路径 + 行范围）与
>    `bash`（实际执行过的命令：命令 + 退出码 / 超时；非零退出与超时也算依据），
>    去重、上限 12 条（拍的，M7-15 校准）；改动清单只取 `file_write` / `file_edit` 的
>    `SideEffectEvent`；嵌套委派沿 `agent_spawned` 展开子树汇总。
> 5. **子返回同时走 inbox**（为 M7-6 统一交接通道）：阻塞委派完成后把同一段三段回传排进
>    父 inbox；`drain_steering` 检测到它已是 `delegate` 工具结果时只消费不重复插消息。
> 6. **失败路径**：子任务异常转成 `is_error=True` 的三段回传（父循环继续、子记 `agent_finished`
>    `reason=error`）；父取消 / 批次取消经 `ctx.cancel.on_cancel` 停掉子智能体并回收。
>
> **局限：**
> - 委派是阻塞的（子智能体跑完才返回工具结果）；非阻塞委派（父先继续、子返回从 inbox 到达）
>   尚无 `delegate` 工具的开关，inbox 通道已就绪；
> - 默认写隔离档下子智能体不能写主工作区（M7-7 已落地默认档私有目录；工程档 worktree 在 M7-8）；
> - `evidence` 上限 12 条是拍的；嵌套委派时孙子的依据也会汇入，条数仍受同一上限约束；
> - 子返回已作为工具结果时不再插 `HarnessMessageEvent`——是去重，不意味着"子返回经 inbox
>   异步到达"的路径已接在 `delegate` 上。

## 一、目标

把委派做成**一种工具调用**（ADR-0004 决定 3）：模型调 `delegate(spec, task)`，
harness 派生一个子智能体，**子智能体的完整上下文不进父上下文，只回传结果摘要**。

三条必须同时成立：

1. **回传格式** = 结果 + 关键依据 + 改动清单（路线图"额外要求"与 ADR-0004 的委派成本三条）；
2. **委派工具的描述必须写明"什么时候不该用"**（短任务直接做；只有需要读很多材料、
   或并行做互相独立的事、或需要一块干净上下文时才委派）；
3. **委派是贵的** → 子智能体默认最窄边界。

"关键依据"多少合适是本步要定的：太多就失去隔离上下文的意义，太少父智能体无法判断
（ADR-0004 的代价清单点名了这一条）。

## 二、依赖

M7-4（边界与预算沿树继承）。

## 三、交付物

- `src/meteor/agent/delegate.py`（新建）：构造 `delegate` 工具（**不放 `tools/`**——
  `tools/` 不能依赖 `agent/`，守卫规则 1；D2）；
- `create_builtin_registry(extra_tools=…)`：由 `app/` 装配时把 `delegate` 传进去，
  **保持说明书顺序稳定**（前缀缓存）；
- 回传结构：`result` + `evidence`（关键依据）+ `changes`（改动清单）三段，缺一不可；
- 工具说明书文案（含"什么时候不该用"）；
- 测试：`tests/test_m7_delegate.py`。

## 四、验收标准

- **真实 `run_agent`** 里模型调 `delegate`、子智能体跑完、父拿到三段回传；
- 子智能体的完整上下文**不进**父上下文（抓包确认：父的请求里没有子的中间消息）；
- 委派**不能**放宽边界：子 spec 要更宽的边界时拒绝（接 M7-4 的收窄器）；
- 说明书顺序稳定（`delegate` 追加在内置原语之后，不抖动前缀）；
- 深度上限生效（`max_depth`）；并行委派两个子智能体互不污染；
- 恢复 / 分叉回归；`loop.py` 未动；2109 零回归；`basedpyright` 0/0。

- **通用六项全绿**：真实 `run_agent` 端到端、恢复 / 分叉回归、`basedpyright` 0 error / 0 warning、
  `loop.py` ≤ 300（且 `< 291`）、架构守卫全过（条数同步 `development.md`，有元测试守）、2109 基线零回归。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 落点踩守卫 | 工具构造在 `agent/`，装配在 `app/`；`tools/` 一行都不改 |
| "关键依据"过多或过少 | 先定一个可判定的口径（如"引用了哪些文件 / 哪条命令的输出"），实验在 M7-15 校准 |
| 说明书变长 | 委派工具的描述每轮重付成本（ADR-0004 代价清单）；文案要短而准 |
| 回传被模型当成授权 | 回传是**数据**不是授权；子智能体不能决定父的边界 |
