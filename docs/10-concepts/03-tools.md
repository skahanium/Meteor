# 03 · 工具：模型提议、框架执行

> 状态：已定稿

## 先讲问题

模型本身只有嘴、没有手。它既不能读磁盘上的文件，也不能在终端里跑测试。

但把"手"交给模型时，最容易产生一个错觉：**以为模型真的在调用你的 Python 函数。**
事实恰恰相反——模型永远只吐文本。它发出的所谓"工具调用"，本质上只是一段结构化提议：

```json
{"id": "c1", "name": "read_file", "arguments": "{\"path\": \"notes.md\"}"}
```

**真正决定要不要执行、校验参数、限制边界、截断输出、并把结果贴回对话的，始终是外面的 harness。**
这个"模型提议、框架执行"的分离，是一切安全与可靠性的立足点。

## 最小做法

一个工具只有两样东西：**给模型看的说明书** + **一个执行函数**：

```python
@dataclass(frozen=True)
class Tool:
    name: str
    description: str            # 每轮都要重付 token 的固定成本
    parameters: dict[str, Any]  # JSON Schema
    execute: Callable[[dict[str, Any], ToolContext], Awaitable[ToolResult]]
```

模型提议调用时，harness 走一条固定流水线：

```
ToolCallBlock（模型提议）
  │
  ├─ 1. 查工具表（不存在 → 返回可读错误，不崩循环）
  ├─ 2. 解析 arguments JSON（残缺 / 非对象 / 非标准常量 → 返回可读错误）
  ├─ 3. 参数校验（按 JSON Schema 给出字段路径错误）
  ├─ 4. 权限判定与审批（M3 接入：allow / deny / ask，失效即拒绝）
  ├─ 5. 执行工具（捕获普通异常转为错误结果；取消异常向上透传）
  ├─ 6. 截断超长输出（保留首尾、截断中间）
  └─ 7. 包装为带 tool_call_id 配对的 ToolResultBlock
```

## 真实世界的麻烦

把工具放进真实循环里，很快会碰到六个绕不开的坑：

| 麻烦 | 为什么不能忽略 |
|---|---|
| **Python 的 `isinstance(True, int)`** | 模型传 `"limit": true` 时，粗心的校验器会把它当整数 `1` 放过去；`enum` 里 `True == 1` 也会误判 |
| **输出太长把窗口塞爆** | 一条 `cat` 或构建日志就能吐出几十万字符，直接贴回对话会把上下文打满 |
| **单个工具崩掉整个会话** | 文件不存在、命令退出码非 0、JSON 少了个括号都是常态——必须转成可读错误喂回模型，让它自己修正 |
| **孤儿孙进程锁死管道** | `bash -c "sleep 30 &"` 超时或取消时，只杀 bash 主进程没用，后台孙进程仍占着 stdout 管道，进程永远回收不了 |
| **抢占终端 stdin** | 子进程继承了 TUI 的标准输入，一旦执行 `cat` 或交互式提示就会挂起 |
| **工具太多，说明书太贵** | 工具说明书排在每次请求的最前面——挂几十个工具，每轮都要重付高额固定 token 成本，还会分散模型注意力 |

## Meteor 怎么做

1. **最小结构化原语 + Shell 逃生舱**（[ADR-0016](../20-design/decisions/0016-core-tool-surface.md)）：
   **M1 起内置两个原语**——`read_file`（分页只读、拒绝二进制、在 metadata 记规范路径供 M4 活锁追踪）
   与 `bash`（通用逃生舱与 L1/L2 自造工具底座，独立进程组 + `stdin=DEVNULL` + 超时/取消杀整棵进程树）；
   **M3 补齐了 `write_file` / `edit_file`**（原子替换、唯一精确匹配、多处匹配报行号），
   核心原语收敛为四个；M7-5 加入 `delegate`（`agent/delegate.py` 构造，`app/tool_wiring.py`
   装配时追加在内置原语之后——`tools/` 不能依赖 `agent/`，说明书顺序保持稳定）。
   四个核心原语的说明书（当前估算 582 token）已占首轮输入的大头；
   M4 按 ADR-0014 默认再注册两个上下文控制原语，工具说明书升到 842 token
   （+260 token，+44.7%）——实测数据见 [原理 02 · 规律 3](02-context-assembly.md)。
2. **安全与规范在管道里，不在工具里**（[解耦地图](../20-design/decoupling.md)）：
   工具本身不做参数校验、权限判断或输出截断，全部收口在 `meteor/tools/pipeline.py`；
   内置原语、自造工具（L2）和 MCP 工具走完全同一条路。
   **M7-13 起 L2 已落地**：模型调元工具 `register_tool` 把「名字 + 参数 Schema + 命令模板」注册成真工具（`agent/self_built.py` 构造、`app/tool_wiring.py` 装配）；实现是命令模板（占位符 `{{参数名}}` 必须在引号之外——值由 harness 负责 shell 引用）、调用时走 `bash` 那条路径；每会话上限 20 个、连续 6 轮没被调用在拥有者自己的 turn 边界摘除；A 造的工具只有 A 与它的后代能用（[ADR-0026](../20-design/decisions/0026-self-built-tools-l2.md)）。
3. **按类型分档的输出截断**（M4-6）：
   文件内容上限最大（要完整，模型要读懂结构，20000 字符）、命令输出居中（首尾最有用，
   中间可丢，12000 字符）、**错误信息最小**（模型需要的是原因，不是整段堆栈，4000 字符）；
   截断时保留首尾并写明**省了多少字符 / 估算多少 token / 完整内容在哪**——
   最后一项让模型能自己决定要不要去读完整内容。
   **不改说明书文本**：当前六个工具的说明书估算 842 token，占首轮输入九成以上，
   改它等于打掉缓存。M7-5 的 `delegate` 只在 `app/` 装配时追加在尾部（第 7 个），
   它的说明书写明「什么时候不该用」，每轮同样重付——委派是有成本的。
   三档上限是拍的，**待实测调整**。
3b. **上下文控制原语**（M4-4，`tools/context_control.py`）：
   `mark_context` 与 `sweep_context` 把"清理什么、何时清"交到模型手里
   （[ADR-0014](../20-design/decisions/0014-context-edit-scheduling.md) 定稿的立场）。
   四条纪律：

   - **默认注册**（`create_builtin_registry(context_control=False)` 可关）：
     ADR-0014 定稿"由谁做"= 交给模型，不注册它们模型手里就没有清理的能力，
     "交给模型"就成了空话。**代价要说清**：多两个工具就多两份每一轮都要重付的
     说明书成本（当前估算 582 → 842 token，+44.7%），模型每次调用它们还要多付
     一轮工具调用的 token（实验里约 +2～3%；LazySweep 下模型标记甚至 +16～24%）——
     这是为"模型能自己管"付的固定成本，不是免费的；
   - **零打扰**：两个工具都不碰文件系统、不起子进程，声明为边界内的 `read` 动作，
     判定器直接放行——压缩能力不该让人点头；
   - **按 `tool_call_id` 寻址，不按日志序号**：模型只知道自己的调用 id，
     不知道日志 `seq`（序号是日志的位置属性）。实验实测过按 `seq` 寻址的后果——
     模型自管两格**永远空转**，因为模型无从填出正确序号；
   - **`sweep_context` 只是请求**：真正扫哪几条由装配器判定（暂停期间不扫、
     不存在的 id 不扫、一个 id 认不出就**一个都不扫**——猜着扫一半比不扫更糟）。
     工具不能绕过暂停标记直接清，否则活锁防护形同虚设。
4. **手写参数校验器**（[ADR-0003](../20-design/decisions/0003-python-and-dependencies.md)）：
   `meteor/tools/validate.py` 约 160 行，严格区分 `bool` 与数字，报错精确到字段路径（如 `$.offset`），
   不引入重型校验框架。
4b. **委派工具 `delegate(spec, task)`**（M7-5，`agent/delegate.py`）：
   委派是**一种工具调用**，不是循环里的分支。模型调它 → harness 用 `spawn_inherited_child`
   派生一个继承后的子智能体（边界 = 父 ∩ 子、判定器从父引擎派生、预算不更宽、深度递减；
   不显式给边界时**默认写隔离档：读工作区、只写 `.meteor/agents/<agent_id>/`**，父为只读时子也保持只读）
   → 子跑完 → 父只拿到三段回传：
   **`result`（结论）+ `evidence`（关键依据：读了哪些文件 / 跑了哪条命令）+ `changes`（改动清单）**，
   缺一不可。子智能体的完整上下文**不进**父上下文（上下文投影只取各自 `agent_id` 的事件）。
   工具说明书写明「什么时候不该用」（短任务直接做；需要读很多材料 / 并行独立工作 /
   干净上下文时才委派）。默认档的改动清单从子智能体**私有目录扫描**得出（相对工作区路径，
   不靠模型自报；嵌套委派沿 `agent_spawned` 展开子树）；关键依据从子智能体日志的工具结果
   metadata 汇总；工程档（M7-8，`write_isolation="git-worktree"`）的改动清单来自
   `git add -N` + `git diff --name-status HEAD` 摘要（排除 `.pytest_cache` / `__pycache__` 等缓存），
   回传里附 worktree 路径 / 分支 / 基础提交 / diff 统计；非 Git 或零 commit 自动降级默认档
   并在回传里明确写 `[写隔离降级]` 原因。父智能体审查后用 `merge_worktree` 显式合并
   （`add -N` → `diff --binary HEAD` → 主工作区 `git apply`；冲突不覆盖、保留 worktree）。

5. **零悬空 `tool_call_id`**：
   无论是输出截断（`finish_reason == "length"`）整批拒执行，还是工具执行中途被 Ctrl-C 取消，
   循环都会为当轮每一个工具调用按原序补齐 `ToolResultEvent`，保证下一轮对话依然合法。

## 动手验证

```bash
pdm run pytest -v tests/test_tool_validate.py tests/test_tool_pipeline.py \
  tests/test_tool_read_file.py tests/test_tool_write.py tests/test_tool_bash.py
```

下一步可以读 [调试指南](../30-guide/debugging.md)，看怎么用 `--json` 事件流和 X 光片排查真实运行中的工具与上下文问题。
