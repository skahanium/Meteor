# Meteor 设计总览

> 状态：已定稿（架构层面）。各模块的细节设计随实现阶段补充。

这一页是设计篇的入口：讲 Meteor 分成哪几层、每层负责什么、层与层之间怎么交互。
读之前建议先读 [愿景](../00-why/vision.md) 和 [设计原则](../00-why/principles.md)。

## 一、分层结构

![Meteor 架构分层](architecture.svg)

**依赖方向的含义**：循环层可以调用工具层，但工具层**不能**引用循环层的任何东西。
这不是形式主义——它保证了你可以单独测试工具、单独替换模型、单独加前端，
而不会牵一发动全身。

### 这一区的四张图

| 图 | 讲什么 | 在哪一节 |
|---|---|---|
| [architecture.svg](architecture.svg) | 五层结构、调用向下 / 事件向上 | 本节 |
| [loop.svg](loop.svg) | 一个智能体的主循环与四个钩子点 | [第四节](#四一次完整的数据流) |
| [multi-agent-tree.svg](multi-agent-tree.svg) | 委派、继承、合并 | [第五节](#五多智能体怎么嵌进来) |
| [boundary.svg](boundary.svg) | 三个层次 + 拦截三级与恢复 | [能力边界](boundary.md) |

图是用手写的 SVG（纯文本，可 diff、可 review）。改了架构就改图——
图和文字不一致，同样视为 bug。

## 二、模块职责

| 模块 | 职责 | 什么时候实现 |
|---|---|---|
| `types.py` | 词汇表：内容块、消息、模型请求、事件、智能体规格、边界（`Boundary` / `SandboxMode`）、预算、价目表；纯数据、零行为，任何层都可依赖 | M1 起（M5 加事件、预算维度与价目表） |
| `cancel.py` | 树形协作取消令牌（沿智能体树与工具任务向下传播） | M1 |
| `config.py` | 配置加载：CLI > 环境变量 > TOML > 默认值（含预算与 `[pricing]` 价目表） | M1（M5 预算配置） |
| `session.py` | 会话身份与目录约定（`SessionInfo`、`session.json`、`tmp/<id>` 临时目录与 `snapshots/<id>` 快照目录、旧路径迁移，工作区之外硬约束） | M2（临时目录 M4，M5-8 迁移与快照目录） |
| `context/log.py` | 只追加的事件日志接缝（`EventLog`）；M1 内存实现，M2 落盘与恢复/分叉 | M1 起（M2 落盘） |
| `context/assembler.py` | 日志 → 模型消息的确定性投影；系统提示分段；**成对跳过**被扫内容；`CompactingAssembler` 在此触发标记/活锁检测/清扫（循环不感知）；填 `cache_breakpoints` | M1 起（M4 压缩） |
| `context/marks.py` | 确定性标记器：四类死内容（已被取代 / 已过期 / 重复 / 相似），零模型调用、零 I/O；畸形 `metadata` 跳过并记警告 | M4 |
| `context/sweep.py` | 租金账本与买断判定（从日志重算，不放内存）；两种触发方式 `lazy_sweep` / `model_self`；只扫真实存在的工具结果 | M4 |
| `context/livelock.py` | 活锁检测（清扫后 2 轮内同路径重读）、提示与暂停；纯函数，暂停状态落日志 | M4 |
| `context/recovery.py` | 恢复时的日志不变量校验（`validate_log`）：`seq` 连续、`tool_call_id` 配对、turn 成对、血缘自洽；只报告不抛异常 | M2 |
| `context/fork.py` | 分叉点解析（`ForkPoint`）与只读视图（`ForkView`）；`append()` 抛错——写视图等于改写历史 | M2 |
| `model/` | `ModelProvider` 接口 + Chat Completions（DeepSeek）适配器；`retry.py` 重试/退避 + `fallback.py` 降级包装 | M1（M5 加固） |
| `tools/` | 工具定义 + 执行管道：校验 → 权限 → 执行 → 截断 → 记录；内置最小原语；`snapshot.py` 提供写前快照存储（M5-9） | M1 起（M5 快照） |
| `permission/` | 进程内判定器 + 规则集（allow / deny）+ 审批协议，失效即拒绝（**已落地**）；`paths.py` 的包含判定在 macOS 上按大小写不敏感比较 | M3 起（M5 修正路径比较） |
| （第 1 级收窄）`tools/shell.py` | 轻层跨平台 Shell 提供者：窄模式只放行只读管道命令。操作系统级沙箱是第 2 级，M6 才做（ADR-0007）；目前**没有** `sandbox/` 目录 | M3 起 |
| `agent/` | 智能体句柄、事件流、状态快照、核心循环、恢复（`restore_agent`）、分叉（`fork_agent`）、预算账本（`budget.py`）、中断清理（`cleanup.py`：登记簿 / spill 清理 / 未收尾 turn 兜底）、撤销（`undo.py`，M5-10）；M7 补齐树、委派、消息 | M1 起（M2 恢复/分叉，M5 预算/清理/快照与撤销，M7 完整） |
| `app/` | CLI 入口、会话接线 `session_wiring.py`（新建 / 恢复 / 分叉 / 离线撤销）、JSON 模式、终端 REPL（`banner.py` 横幅、`approver.py` 终端审批）、共享取消辅助 `turn.py`、`model_wiring.py`（模型栈：重试 / 降级包装并把尝试事件记到当前智能体）、`permissions.py`（宪法层接线：会话日志与快照目录） | M1 起（M2 接线，M3 审批，M5 模型栈与宪法层） |
| `testing/` | 假模型服务器 + 抓包 + 重放；M4 的 2×2 压缩实验脚本（`compaction_experiment.py`，可复跑） | M0（M4 实验） |

## 三、三个关键接口

接口是学习的抓手——**类型写清楚了，架构就自己显形了**。

### 1. 模型：harness 只认识这个接口

```python
class ModelProvider(Protocol):
    async def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncIterator[ModelStreamEvent]: ...

# 消息内容块（推理块作为一等公民，适配 DeepSeek 等 2026 推理模型）
ContentBlock = TextBlock | ReasoningBlock | ToolCallBlock | ToolResultBlock

@dataclass(frozen=True)
class ModelRequest:
    system: tuple[SystemSection, ...]   # 稳定前缀，分段
    messages: tuple[Message, ...]       # 只追加的历史（投影结果，含 ContentBlock）
    tools: tuple[ToolSpec, ...]         # 工具说明书（最小结构化原语 + 自造工具）
    cache_key: str | None = None        # 会话/智能体缓存亲和标识
    cache_breakpoints: tuple[int, ...] = ()  # 建议缓存断点（供支持的厂商使用）
```

换厂商 = 换个实现，循环一行都不用改。

### 2. 工具：纯数据 + 一个函数

```python
@dataclass(frozen=True)
class Tool:
    name: str
    description: str            # 给模型看的说明书——每轮都要重付成本
    parameters: dict            # JSON Schema
    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult: ...
```

**安全在管道里，不在工具里**。工具自己不做权限判断，
管道负责：校验参数 → 权限检查 → 执行 → 截断输出 → 记日志。
这样内置工具和模型自造的工具走的是同一条路，没有"自己造的宽松一点"。

### 3. 上下文：日志 → 模型看到的东西

```python
class ContextAssembler(Protocol):
    def assemble(
        self,
        log: EventLog,
        agent_id: str,
        spec: AgentSpec,
        tools: tuple[ToolSpec, ...],
    ) -> ModelRequest: ...
```

模型看到的消息序列永远是从日志**投影**出来的，不直接维护（原则 2）。

### 4. 前端：核心只发事件

前端是**事件的消费者**，不读核心内部状态，也不调用核心内部函数（见 [ADR-0011](decisions/0011-frontend-architecture.md)）。
事件流要满足三条：每个事件带 `agent_id` / `parent_id`；事件自描述；
有一份"当前状态"快照（供前端启动和重连时拿到全貌）。

路线：M1 做 REPL + JSON 模式，M7 换 Textual TUI，Web 暂不做。

## 四、一次完整的数据流

![run_agent 循环](loop.svg)

以"用户问了一句话"为例，数据怎么在层之间流动：

```
1. 用户输入
   └→ app/cli 收到，调用 agent.add_user_message(text)
2. AgentHandle
   └→ record(user_message)：先写日志（分配 seq），再发事件
   └→ 调用 run_agent(agent)
3. run_agent 循环
   ├→ budget.check_stop_detail(...)     步数 / token / 成本 / 连续截断
   ├→ agent.assembler.assemble(...)     从日志投影出 ModelRequest
   ├→ _stream_reply(agent, request)     流式拿回复，实时广播 delta 事件
   ├→ agent.record(assistant_message)   先记账，再处理
   ├→ finish_reason == "length"？→ 整批工具拒执行（配对记账），回到开头（纯文本截断同样继续）
   ├→ 没有工具调用？→ 结束
   ├→ _execute_tool_batch(...)          并行；管道：校验 → 权限 → 执行 → 截断
   ├→ agent.record(tool_result) × N     按原 tool_calls 顺序落账
   └→ 回到循环开头
4. 每一步都发出事件
   └→ app/（JSON 模式、REPL）订阅事件，渲染到终端或 stdout
```

注意三点：

- **前端只订阅事件**，不直接碰核心。所以加新前端（JSON、Web）不用改循环；
- **模型回复先记账再处理**。即使后面出错，日志里也有这一轮；
- **上下文每次重新投影**，不缓存。日志变了，下一次请求自然跟着变。

另外两条 M1 落地时确认过的纪律：

- **前端崩了不能掀翻核心**：监听器抛异常会被 `EventStream` 捕获、记入 `listener_errors`，
  并在原事件之后追加一条 `ErrorEvent`——主循环照常跑完，`tool_call_id` 不会悬空；
- **序号只能由日志分配**：`EventLog.append()` 永远覆盖调用方传入的 `seq`，
  这是 M2 重放、恢复与分叉依赖"每条事件唯一且单调"的前提。

## 五、多智能体怎么嵌进来

![多智能体树](multi-agent-tree.svg)

多智能体不是新的一层，而是**循环的参数化 + 一种工具**。

```python
@dataclass(frozen=True)
class AgentSpec:          # 一个智能体的"身份 + 能力"（静态声明，在 types.py）
    name: str
    model: str
    boundary: Boundary                # 它的能力边界（只能比父节点更窄）
    system_sections: tuple[SystemSection, ...]
    allowed_tools: tuple[str, ...] | None   # 可用工具名（None = 不收窄）
    budget: Budget                    # 每轮步数 / 会话累计 token / 会话累计成本（元）
    max_depth: int = 3

@dataclass
class AgentHandle:        # 运行中的智能体（运行期绑定，在 agent/handle.py）
    id: str
    spec: AgentSpec
    model: ModelProvider             # 模型提供者接口
    tools: ToolRegistry              # 工具表（按 allowed_tools 收窄）
    parent_id: str | None
    log: EventLog                    # 事件日志（带 agent_id / parent_id）
    assembler: ContextAssembler      # 日志 → ModelRequest 的投影器
    events: EventStream              # 对外事件流（前端只订阅它）
    cancel: CancelToken              # 取消令牌（向下级联）
    status: AgentStatus              # 运行态：供快照读取
    step: int
    active_tool_calls: tuple[str, ...]
```

`AgentSpec` 是纯静态数据，放在最底层的 `types.py`；`AgentHandle` 持有运行期协作对象
（模型、工具表、日志、投影器、事件流、取消令牌），放在 `agent/` 层。
这样 `types.py` 永远不需要反向依赖上层的协议接口。

`inbox`（转向消息 / 子节点返回）在 M7 与多智能体一起加入。

四个关键设计：

1. **委派是一种工具调用**：模型调 `delegate(spec, task)`，harness 派生一个子智能体；
2. **日志带血缘**：每条事件都有 `agent_id` 和 `parent_id`，整棵智能体树共用一个日志；
   某个智能体的上下文 = "从日志里投影出属于它自己那条血缘路径的事件"；
3. **子智能体的完整上下文不进父智能体的上下文**，只回传结果摘要——
   这是用子智能体的首要理由（隔离上下文）；
4. **边界与预算沿树继承**：子节点的边界 = 父边界 ∩ 子规格，**永远不能更宽**；
   预算有树级总量和每节点上限；取消向下传播；
5. **子智能体采用两档写隔离**：默认档（研究/文档型）写 `.meteor/agents/<id>/`；
   工程档（改代码并自跑测试，需父节点显式委派）在 Git 仓库下使用独立 `.meteor/worktrees/<id>/`；
   无论哪一档，父智能体都是唯一能写主工作区的角色，负责审查并合并产出
   （见 [ADR-0004](decisions/0004-multi-agent-first-class.md) 的"并发与写目录"）；
6. **委派有成本**：子智能体返回"结果 + 关键依据 + 改动清单"，
   委派工具的描述要劝阻在短任务上滥用（见 [ADR-0004](decisions/0004-multi-agent-first-class.md) 的"委派的成本"）。

## 六、目录结构

```
src/meteor/
  types.py          词汇表（所有模块共享的类型）
  cancel.py         树形协作取消令牌
  config.py         配置加载
  session.py        会话身份、元信息与目录约定（工作区之外硬约束）
  context/          事件日志接缝 + 上下文投影 + 审计投影
                    + 标记（marks）+ 清扫（sweep）+ 活锁检测（livelock）
    log.py          EventLog 协议、InMemoryLog、FileSessionLog 与只读解析
    assembler.py    日志 → ModelRequest 的确定性投影；CompactingAssembler 触发压缩；
                    填 cache_breakpoints
    marks.py        确定性标记器（四类死内容，零模型调用）
    sweep.py        租金账本、买断判定与清扫摘要
    livelock.py     压缩后重读检测、harness 提示与暂停
    recovery.py     恢复时的日志不变量校验（validate_log）
    audit.py        权限审计投影（记账四项，给人看不进模型）
    fork.py         分叉点解析（ForkPoint）与只读视图（ForkView）
  model/            模型提供者接口与适配器
    base.py         ModelProvider 协议与异常体系
    chat_completions.py   DeepSeek 流式适配器
    retry.py        重试与退避包装（零事件才重试、Retry-After 优先）
    fallback.py     重试耗尽后的显式备用模型/端点降级包装
  tools/            工具定义与执行管道
    base.py         Tool / ToolContext / ToolRegistry
    validate.py     手写 JSON Schema 校验器
    truncate.py     输出截断
    pipeline.py     统一执行管道（含按类型分档截断与完整输出落盘）
    read_file.py    内置原语：分页读文件
    write_file.py   内置原语：原子写文件
    edit_file.py    内置原语：唯一精确匹配编辑
    context_control.py  上下文控制原语：mark_context / sweep_context
    bash.py         内置原语：执行命令
    shell.py        轻层跨平台 Shell 提供者
    snapshot.py     写前快照存储（capture / restore / manifest，M5-9）
  permission/       权限判定、规则集与审批协议（M3 已落地）
    paths.py         路径规范化与边界包含判定
    rules.py         三维度规则集（只接受 allow / deny）
    engine.py        进程内判定器（宪法层硬编码）
    approval.py      审批协议与 DenyAllApprover
  agent/            智能体
    handle.py       AgentHandle / RunResult（挂载清理登记簿）
    events.py       事件流与状态快照
    loop.py         核心循环 run_agent（try/finally 收尾，271 行）
    cleanup.py      资源清理登记簿、spill 清理、未收尾 turn 兜底（M5-7）
    tool_results.py 工具结果按原序落账（含取消/异常配对）
    budget.py       预算账本、价目表、成本计价与停止判定（从日志重算）
    undo.py         撤销规划与还原（plan_undo / apply_undo，只追加 UndoEvent，M5-10）
    recovery.py     从落盘日志重建句柄（restore_agent / RestoredAgent）
    fork.py         复制前缀建新分支（fork_agent / ForkedAgent）
  app/              前端
    cli.py          命令行入口（含 --undo-last / --undo-to 离线撤销）
    session_wiring.py  新建 / 恢复 / 分叉 / 离线撤销的公开接线入口
    turn.py         共享的取消辅助：SIGINT/SIGTERM → 协作取消，二次 Ctrl-C 强制中断
    json_mode.py    JSON 模式消费者
    repl.py         终端 REPL 消费者（/undo、/compact 等斜杠命令）
    banner.py       REPL 启动横幅
    approver.py     终端审批器
    permissions.py  宪法层接线（会话日志与快照目录模型不可读写）
    model_wiring.py 模型栈：重试 / 降级包装与 ModelAttemptEvent 记账
  testing/          假模型、抓包、重放（compaction_experiment.py 为 M4 实验脚本）
tests/              测试
docs/               文档
```

## 七、这一区的其他文档

| 文档 | 内容 |
|---|---|
| [boundary.md](boundary.md) | 能力边界的完整定义（哪些信任、哪些要批准、哪些永不） |
| [decoupling.md](decoupling.md) | 解耦地图：哪里解耦、哪里故意不解耦 |
| [decisions/](decisions/README.md) | 所有架构决策记录（ADR） |

各模块的详细设计（工具管道、上下文装配、多智能体）不在长期文档里——
它们会在对应阶段开工前写进 [`notes/`](../../notes/README.md)，阶段结束后把仍然成立的结论
回写进上面这几份文档。
