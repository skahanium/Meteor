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
| `types.py` | 词汇表：消息、工具调用、工具结果、事件、智能体规格、边界 | M1 |
| `log.py` | 只追加的事件日志；恢复、重放、分叉 | M2 |
| `model/` | `ModelProvider` 接口 + 适配器；重试/降级包装 | M1（M5 加固） |
| `tools/` | 工具定义 + 执行管道：校验 → 权限 → 执行 → 截断 → 记录 | M1 起 |
| `context/` | 日志 → 模型消息的投影；系统提示分段；压缩边界 | M1 起（M4 压缩） |
| `permission/` | 规则集（allow / deny / ask）+ 审批接缝，失败即关闭 | M3 |
| `sandbox/` | 边界定义 + 沙箱提供者（三阶段） | M3 起 |
| `agent/` | 智能体句柄、智能体树、循环、委派、消息、预算 | M1 起（M7 完整） |
| `app/` | 终端 REPL、JSON 模式 | M1 起 |
| `testing/` | 假模型服务器 + 抓包 + 重放 | M0 |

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
    def assemble(self, log: SessionLog, view: ViewOptions) -> ModelRequest: ...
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
   └→ app/cli 收到，交给 SessionRunner
2. SessionRunner
   └→ 写一条 user_message 事件到日志
   └→ 调用 run_agent(agent)
3. run_agent 循环
   ├→ context.assemble(agent)      从日志投影出 ModelRequest
   ├→ model.stream(request)        流式拿到模型回复
   ├→ log.append(reply)            先记账
   ├→ 没有工具调用？→ 结束
   ├→ tools.execute(calls)         管道：校验 → 权限 → 执行 → 截断
   ├→ log.append(results)
   └→ 回到循环开头
4. 每一步都发出事件
   └→ app/cli 订阅事件，渲染到终端
```

注意三点：

- **前端只订阅事件**，不直接碰核心。所以加新前端（JSON、Web）不用改循环；
- **模型回复先记账再处理**。即使后面出错，日志里也有这一轮；
- **上下文每次重新投影**，不缓存。日志变了，下一次请求自然跟着变。

## 五、多智能体怎么嵌进来

![多智能体树](multi-agent-tree.svg)

多智能体不是新的一层，而是**循环的参数化 + 一种工具**。

```python
@dataclass
class AgentSpec:          # 一个智能体的"身份 + 能力"
    name: str
    system_sections: tuple[str, ...]   # 它自己的系统提示分段
    tools: ToolScope                  # 它能用的工具集（可收窄）
    boundary: Boundary                # 它的能力边界（只能比父节点更窄）
    model: str
    budget: Budget                    # 轮数 / token / 成本
    max_depth: int = 3

@dataclass
class AgentHandle:        # 运行中的智能体
    id: str
    parent_id: str | None
    spec: AgentSpec
    log: SessionLog                  # 它自己的事件日志（带 agent_id）
    inbox: asyncio.Queue             # 转向消息 / 子节点返回
    cancel: CancelToken
```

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
  log.py            会话日志
  model/            模型提供者接口与适配器
  tools/            工具定义与执行管道
  context/          上下文装配
  permission/       权限规则与审批
  sandbox/          边界与沙箱提供者
  agent/            智能体、树、循环、委派
  app/              前端（cli 等）
  testing/          假模型、抓包、重放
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
