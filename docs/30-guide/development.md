# 开发指南

> 状态：已定稿

## 环境准备

需要：

- **Python 3.11 或更高**（推荐 3.13+；开发时用的是 3.15）；
- **[pdm](https://pdm-project.org/)**（项目管理）；
- **[uv](https://docs.astral.sh/uv/)**（pdm 的后端，负责建虚拟环境和装包）；
- **git**。

安装 pdm 和 uv（macOS / Linux）：

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh      # 装 uv
curl -LsSf https://pdm-project.org/install-pdm.py | python3 -   # 装 pdm
```

Windows 用 PowerShell：

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
powershell -ExecutionPolicy ByPass -c "irm https://pdm-project.org/install-pdm.py | python3 -"
```

## 拉下来跑起来

```bash
git clone <仓库地址> Meteor
cd Meteor
pdm install          # 建虚拟环境 + 装依赖（uv 负责实际安装，很快）
pdm run pytest       # 跑测试

# 跑起来（M1 起可用；需要先设置 API Key）
pdm run meteor keys set default             # 把 API Key 存进系统钥匙串（不回显；ADR-0027）
pdm run meteor                              # 交互式 TUI（需要终端；无终端用 -p / --json）
pdm run meteor -p "看看目录里有什么"          # 单次任务，输出到终端
pdm run meteor -p "看看目录里有什么" --json   # 单次任务，输出 JSONL 事件流

# 也可以用环境变量（临时覆盖，优先级高于配置档案）
export DEEPSEEK_API_KEY=sk-...
```

`pdm install` 做了什么：

1. 读 `pyproject.toml` 里的依赖声明；
2. 在项目目录下建 `.venv`（因为 `pdm.toml` 里配置了 uv 后端）；
3. 用 uv 把依赖装进去；
4. **把本项目自己也装进环境**（可编辑方式）。

第 4 步是 `src/` 布局能工作的前提：测试时导入的是"安装后的包"，
而不是碰巧在当前目录的源码。源码改了不用重装，改了 `pyproject.toml` 才需要重新 `pdm install`。

## 常用命令

| 命令 | 作用 |
|---|---|
| `pdm install` | 建环境 + 装依赖（第一次跑，或依赖变了之后） |
| `pdm add httpx` | 加一个运行时依赖 |
| `pdm add -d pytest` | 加一个开发依赖（`-d` = dev group） |
| `pdm remove <包名>` | 删依赖 |
| `pdm run pytest` | 在项目环境里跑测试 |
| `pdm run basedpyright` | 全项目类型检查（提交前要求 0 errors / 0 warnings） |
| `pdm run pytest -v tests/test_agent_loop.py` | 只跑一个测试文件 |
| `pdm run meteor` | 启动终端 TUI（需要 TTY；等价于 `pdm run python -m meteor`） |
| `pdm run meteor keys list` / `set <名字>` / `use <名字>` / `remove <名字> --yes` | 管理 API Key 配置档案（系统钥匙串为主、0600 文件回退，ADR-0027） |
| `pdm run meteor -p "任务"` | 单次任务模式 |
| `pdm run meteor -p "任务" --json` | 单次任务 + JSONL 事件流（脚本与 CI 用） |
| `pdm run meteor --profile <名字> -p "任务"` | 临时用指定配置档案（不改 active） |
| `pdm run python docs/30-guide/check_svg.py` | 校验 `docs/20-design/*.svg`（改过架构图后必跑） |
| `pdm run python -m meteor.testing.capture <抓包.jsonl>` | 把抓包渲染成 X 光片 |
| `pdm list` | 看装了什么 |

**不要直接用 `pip install`**——那会绕过锁文件，导致环境和声明不一致。

## 配置文件

| 文件 | 作用 |
|---|---|
| `pyproject.toml` | 项目元数据、依赖、构建后端、pytest 配置 |
| `pdm.toml` | pdm 的项目级配置（这里是启用 uv 后端） |
| `pdm.lock` | 锁定的精确版本（**自动生成，不要手改**） |
| `pyrightconfig.json` | 类型检查配置（见下） |
| `.zed/settings.json` | Zed 的项目级配置：让 basedpyright 用项目的 `.venv` |

### 类型检查

编辑器（Zed 用 basedpyright）会对 Python 做类型检查。命令行跑完整的 basedpyright：

```bash
pdm run basedpyright        # 全项目类型检查；提交前要求 0 errors / 0 warnings
```

`basedpyright` 是 dev 依赖（`pdm add -G dev basedpyright`），`pdm install` 会一并装上。
它自带 Node 运行时（依赖 `nodejs-wheel-binaries`），**不需要系统里另装 Node**。

只查语法时用标准库即可：

```bash
pdm run python -m py_compile src/meteor/agent/loop.py
```

`pyrightconfig.json` 关掉了若干条与 `Any` 相关的警告，原因是这个项目大量处理
**外部的无类型数据**（模型 API 的 JSON 响应、SVG 文件），`Any` 在那里是诚实标注，
不是偷懒。其他规则保持 `recommended` 模式——**类型错误（error）不会关掉**。

如果以后项目里出现需要严格类型的地方（比如核心数据结构），把对应规则调回 `error`。

## 目录结构

```
Meteor/
  src/meteor/        源码（分层见 docs/20-design/overview.md 第六节）
    types.py cancel.py config.py    词汇表 / 取消 / 配置
    context/ model/ tools/ permission/ sandbox/ hooks/ skills/ mcp/ agent/ app/ testing/
  tests/             测试
  docs/              文档体系
  notes/             短期文档（阶段计划、调研笔记；过时即删）
  pyproject.toml
  pdm.toml
```

`src/` 布局的好处：测试时导入的是"安装后的包"，而不是碰巧在当前目录的源码，
能提前发现打包/导入路径问题。

### 架构守卫

分层纪律不是靠自觉，而是靠测试守住的。改过任何模块的导入关系后跑：

```bash
pdm run pytest -v tests/test_architecture_guard.py
```

它目前有 **32 条**，检查这些事：各层只向下依赖（`types` / `cancel` 不导入任何内部模块，
`model` / `tools` / `context` 互不越权，`agent` 不依赖 `app`）、
**`context/` 与 `tools/` 互不依赖**（路径信息从事件 metadata 读，记账走 `ToolContext`）、
**压缩逻辑不得出现在 `loop.py`**（标记 / 清扫 / 活锁只在装配器里）、
业务代码中只有 `model/` 允许导入 `httpx`（原则 5：所有外部通信走一个门）、
前端渲染器（`json_mode` / `stream_render` / **`app/tui/` 整目录**，按 glob 纳入）不访问核心私有属性、不直接引用会话日志实现类（ADR-0011）、
**`permission/` 只依赖 `types.py`**（判定器谁都不认识才能被单独测试）、
**`context/` 不依赖 `permission`**（审计不该知道规则怎么写）、
**`TerminalApprover` 必须在 `app/`**（权限层不认识终端）、
**审批协议必须有第二个实现**（解耦地图 #7 的存在理由）、
**M5 的四个新模块只依赖该依赖的东西**（`SnapshotStore` 不依赖任何 `meteor` 模块；
`agent/undo.py` 只依赖 `types` 与 `tools.snapshot`；`agent/budget.py` 只依赖 `types`；
`model/retry.py` / `model/fallback.py` 不依赖 `agent` 或 `context`——记账靠注入回调）、
**M6 的沙箱与钩子**（`sandbox/` 只依赖 `types` / `cancel` / `permission` 且不碰 `httpx`；
`hooks/` 只依赖 `types` / `cancel`；`tools/pipeline.py` 真的在 `permission` 点触发钩子；
`loop.py` 只接两个点且不超过 300 行；
**钩子装载与触发都不许导入 `subprocess`**——D7"不做子进程钩子"）、
**`skills/` 只依赖 `permission.paths`**（技能是数据，装载层不认识工具、循环与前端）、
**`mcp/` 只依赖 `types` / `cancel` / `permission` / `sandbox` / `tools`、不碰 `httpx`
（只做 stdio）、且 `tools/` 不依赖 `mcp/`**（适配在 `mcp/`，管道里没有 MCP 特殊分支）、
**M7 的 `agent/{delegate,steering,inheritance}.py` 不依赖 `app/` / `testing/`**
（`delegate` 走 `spawn_inherited_child`、不绕过收窄器；`steering` 不自己算压缩，
压缩决策留在 `CompactingAssembler`）、
**M7-7 写隔离不在提示里靠自觉**（`agent/private_dirs.py` 只依赖 `permission.paths`；
判定器与沙箱策略都真的读 `boundary.write_root`；私有目录容器被符号链接占用时拒绝）、
**M7-8 工程档（git worktree）的安全约束**（`agent/worktrees.py` 只依赖 `permission.paths`；
创建用 `add -b` 基于 `HEAD`、合并走 `add -N` + `diff --binary` + `apply`，
不得出现 cherry-pick / 朴素拷贝；回收顺序 `unlock` → `prune` → `branch -D`；
容器被符号链接占用时拒绝）。

**M7-13 / M7-14 没有新增守卫**：`agent/self_built.py` 落在 `agent/` 层（不依赖 `app/`）、
`sandbox/isolation.py` 落在 `sandbox/` 层（实际只 import `meteor.sandbox.base` 与 `meteor.types`），
都被既有的层规则覆盖——M7-16 收尾时逐条核对过，没有为它们开新规则。

**ADR-0027 新增一条**（32）：`credentials.py`（API Key 与配置档案存储）不依赖任何
`meteor.*` 模块——它被配置层、CLI、TUI 与权限层共用，只允许标准库与惰性 `keyring`。


## 代码风格

- 遵循 PEP 8，类型标注尽量写全（对学习者特别重要——类型就是文档）；
- 用 `dataclass` 定义数据，行为放在函数或类的方法里；共享数据结构一律 `frozen=True`；
- 异步优先：所有可能阻塞的调用（模型、子进程、文件）都用 `async`；
- 不用 pydantic 等校验库（见 [ADR-0003](../20-design/decisions/0003-python-and-dependencies.md)）；
- 不引入 AI 框架；
- **文档与代码不一致视为 bug**（原则 8）：改了模块职责、导入方向或接口签名，
  同步更新 `docs/20-design/overview.md`、对应原理文档和架构图（并跑 `check_svg.py`）；
- **对外文本一律转义**：任何拼进终端富文本的动态内容（工具输出、错误消息、路径）
  都要经 `rich.markup.escape`，否则方括号会被当成标记解析。

（格式化工具如 ruff 是否引入，待定。）

## 提交约定

建议用 Conventional Commits：`feat: 添加 bash 工具`、`docs: 补充术语表`、`fix: 修复工具调用配对`。

## 常见问题

**Q：`pdm install` 提示找不到合适的 Python？**
A：pdm 会用它能找到的解释器。可以用 `pdm python install 3.13` 让它下载一个。

**Q：`use_uv` 提示实验性功能？**
A：正常。pdm 的 uv 集成目前标注为实验性（原因见
[ADR-0003](../20-design/decisions/0003-python-and-dependencies.md) 的"项目管理"一节），当前版本工作正常。

**Q：装依赖特别慢，或者 `uv tool run basedpyright` 超时？**
A：先看 pdm 用的是哪个源——`pdm config pypi.url`。本机配的是清华源
（`https://pypi.tuna.tsinghua.edu.cn/simple`），**国内源不经过代理**，实测装
`basedpyright` + 它的 Node 运行时只要几秒。反过来，官方源（`pypi.org` /
`registry.npmjs.org`）在这个网络下要走代理才稳，直接连会掉到几十 KB/s。
所以：**国内源别开代理，官方源必须开代理**，混用会互相拖慢。

**Q：`npx basedpyright` 报出上千个"假"类型错误，连 `dataclass` 都判错？**
A：那是 `~/.npm/_npx/` 里留下了一份**没下完的残缺包**（标准库存根不全，缺 `typing.pyi`）。
判断依据：真实类型错误不会涉及标准库本身，错误数也不会上千。
删掉对应的缓存目录重装；本项目不需要 `npx`——`pdm run basedpyright` 自带完整存根。

**Q：怎么临时加一个依赖试试，不写进 `pyproject.toml`？**
A：`pdm run pip install <包名>`（仅用于试验；确定要用就 `pdm add`）。

**Q：`pdm run meteor` 报"…不是终端（TTY），无法启动 TUI"（退出码 2）？**
A：stdin 或 stdout 不是 TTY（被管道、CI 或重定向接管）。改用单次任务模式
`pdm run meteor -p "任务"`，或加 `--json` 输出事件流。

**Q：不想花真实 API 费用，怎么端到端跑一遍？**
A：对着假模型跑（见 [测试指南](testing.md) 与 [调试指南](debugging.md)）——
本机回环端点不需要 API Key，也自动绕过系统代理。
