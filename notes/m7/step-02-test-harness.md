# M7-2 · 测试基座：树夹具与按 agent 分配剧本的模型桩

> 生命周期：M7 阶段结束时删除。结论回写 `docs/30-guide/testing.md`（树夹具与多智能体模型桩怎么用）、`docs/30-guide/development.md`（若新增守卫）。

> **状态：** 完成

> **落地：**
> - `src/meteor/testing/scripted.py`（约 340 行）：按 ``agent_id`` 分配剧本的进程内
>   ``ModelProvider``——`ScriptedProvider`（身份取自 ``ModelRequest.cache_key``，由装配器填成
>   ``agent_id``）；每 agent 独立序号、独立缓存前缀比对（复用 ``capture.compute_prefix_match``）；
>   未知 agent / 剧本耗尽 / 无 ``cache_key`` 全部显式抛错；无线程、无 sleep、不读时间；
> - `src/meteor/testing/tree_harness.py`（约 230 行）：`build_agent`（支持 ``agent_id`` /
>   ``parent_id`` / 共享 ``logs`` / ``max_depth``）、`AgentTree`（`root` / `child` / `small`，
>   ``max_depth`` 沿树递减、所有节点共享一个日志；M7-3 后接真实父子指针 / 深度 / 取消令牌）、只读视图 ``by_child`` / ``parent_of`` /
>   ``shape`` / ``events_of``；
> - `tests/test_m7_harness.py`（29 个用例，7 个测试类）：并发归属、交错不串号、三次可复跑逐字段相同、
>   按 agent 缓存模拟、树夹具、共享日志通过 ``validate_log``、**不靠 sleep 的 AST 守门**、
>   身份与装配器接线（`cache_key == agent_id`）。
> - 文档回写：``docs/30-guide/testing.md`` 新增「多智能体测试基座（M7-2）」一节 + 回归表一行。

> **新增测试数与文件：** 29 个用例 / 1 个文件（`tests/test_m7_harness.py`；M7-3/M7-4 自查时补 2 格：
> 树夹具真实父子指针、故障步骤独立异常类）；
> 零回归：**2138 passed / 3 skipped**（基线 2109 + 29）；`basedpyright` 0/0；守卫 28 条全过；
> `loop.py` 仍 287 行（**未动**）。

> **与施工单不同需要说明的地方：**
> 1. 施工单写「扩 ``FakeModel`` **或**新增进程内 scripted ``ModelProvider`` 桩」——选了后者
>    （独立模块，不改 `fake_model.py`，零回归风险最小；HTTP 假模型继续测端到端）；
> 2. 树夹具放在 `src/meteor/testing/tree_harness.py` 而非 `tests/conftest.py`——这样其他测试与
>    M7-3 起的用例都能 import，且 `testing/` 已有依赖尺度允许（同 `fake_model` / `fake_mcp`）；
> 3. **实测发现确定性比较要剔除两个计时字段**：`ts` 与 `duration_ms`
>    （`ToolResultEvent.duration_ms` 是墙钟读数，第一次跑就撞上了——`test_same_case_three_times_identical`
>    失败后定位到 seq 6 的 `duration_ms` 5≠4）。这不是基座不确定，是「时间不是状态」；
>    `_drain()` 剔除 `NON_STATE_FIELDS = ("ts", "duration_ms")`；
> 4. 没新增守卫规则（`testing/` 不在分层守卫的受限层里）——所以 `development.md` 的守卫条数不变（28）。

> **局限：**
> - `ScriptedProvider` 只做正常回复（故障步骤显式报错）——故障测试仍然走 HTTP 假模型；
> - 没有「按 agent 发送延迟 / 交错点」的可配置钩子（不需要：不靠 sleep 的纪律禁止）；
> - 树夹具不写 ``agent_spawned`` 日志事件（真实的树派生走 ``agent/tree.py``）；`TreeSnapshot` 在 M7-3 落地。

## 一、目标

**没有确定性的多智能体测试基座，后面每一步的并行验收都是空的**——M6-10 先造假 MCP 服务器、
M6-11/12 的验收才不是空的，M7 是同一件事。

两个缺口：

1. **`FakeModel` 是单一全局剧本计数器**：`claim_step` 在锁内原子分配序号，但**不按 agent 分配**——
   两个子智能体并发请求时"哪一步属于谁"不确定；缓存模拟按全局前缀比对，交错请求会把命中算乱；
2. **没有树夹具**：`tests/test_agent_loop.py:38-61` 的 `make_agent` 硬编码 `id="root"`，
   没有 parent / depth / 子句柄工厂。

本步只做基座，不做树本身（那是 M7-3）。

## 二、依赖

M7-0。**不依赖**探路（M7-1）——基座与 worktree / Textual 无关。

## 三、交付物

- 扩 `src/meteor/testing/fake_model.py`：**按 agent 分配剧本**（每个 `agent_id` 一条独立剧本与序号，
  缓存模拟按 agent 分别比对），或新增进程内 scripted `ModelProvider` 桩
  （`tests/test_session_wiring.py:375` 的 `_NullProvider` 是现成范式）；
- `src/meteor/testing/tree_harness.py`（或 `tests/conftest.py` 夹具）：`make_agent` 支持
  `parent` / `depth` / 子句柄工厂；提供"一棵小树"的现成构造；
- `tests/test_m7_harness.py`：两个子智能体并发时步骤归属确定、同一用例跑三次数字相同、
  **不靠 sleep**（用事件 / 队列同步）。

## 四、验收标准

- 两个子智能体并发请求时，各自拿到**自己那条剧本**的第 N 步（断言归属，不靠时序）；
- 同一用例跑三次，事件序列与 token 数字**逐字段相同**（可复跑）；
- 既有 2109 个用例**零回归**（改 `FakeModel` 的风险全在这条）；
- 基座本身不引入 `httpx` 之外的新依赖；`basedpyright` 0 error / 0 warning。

- **通用六项全绿**：真实 `run_agent` 端到端、恢复 / 分叉回归、`basedpyright` 0 error / 0 warning、
  `loop.py` ≤ 300（且 `< 291`）、架构守卫全过（条数同步 `development.md`，有元测试守）、2109 基线零回归。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 改 `FakeModel` 破坏既有 2000+ 用例 | 先跑全套确认基线；新增能力默认关闭，按 agent 分配是**显式**参数 |
| 进程内桩与 HTTP 假模型行为不一致 | 两者都要保留：HTTP 假模型测端到端，进程内桩测并发与确定性 |
| 用 sleep 换确定性 | 禁止；用 `asyncio.Event` / 队列 / 事件序号同步 |
| 基座体量膨胀 | 目标 800–1100 行；只做"树夹具 + 按 agent 剧本"两件事 |
