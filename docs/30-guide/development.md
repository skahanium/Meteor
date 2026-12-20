# 开发指南

> 状态：草稿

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
| `pdm run python -m meteor` | 在项目环境里跑模块 |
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

编辑器（Zed 用 basedpyright）会对 Python 做类型检查。命令行也可以跑：

```bash
pdm run python -m py_compile src/meteor/testing/fake_model.py   # 只查语法
```

`pyrightconfig.json` 关掉了若干条与 `Any` 相关的警告，原因是这个项目大量处理
**外部的无类型数据**（模型 API 的 JSON 响应、SVG 文件），`Any` 在那里是诚实标注，
不是偷懒。其他规则保持 `recommended` 模式——**类型错误（error）不会关掉**。

如果以后项目里出现需要严格类型的地方（比如核心数据结构），把对应规则调回 `error`。

## 目录结构

```
Meteor/
  src/meteor/        源码
  tests/             测试
  docs/              文档体系
  pyproject.toml
  pdm.toml
```

`src/` 布局的好处：测试时导入的是"安装后的包"，而不是碰巧在当前目录的源码，
能提前发现打包/导入路径问题。

## 代码风格

- 遵循 PEP 8，类型标注尽量写全（对学习者特别重要——类型就是文档）；
- 用 `dataclass` 定义数据，行为放在函数或类的方法里；
- 异步优先：所有可能阻塞的调用（模型、子进程、文件）都用 `async`；
- 不用 pydantic 等校验库（见 [ADR-0003](../20-design/decisions/0003-python-and-dependencies.md)）；
- 不引入 AI 框架。

（格式化工具如 ruff 是否引入，待定。）

## 提交约定

建议用 Conventional Commits：`feat: 添加 bash 工具`、`docs: 补充术语表`、`fix: 修复工具调用配对`。

## 常见问题

**Q：`pdm install` 提示找不到合适的 Python？**
A：pdm 会用它能找到的解释器。可以用 `pdm python install 3.13` 让它下载一个。

**Q：`use_uv` 提示实验性功能？**
A：正常。pdm 的 uv 集成目前标注为实验性（原因见
[ADR-0003](../20-design/decisions/0003-python-and-dependencies.md) 的"项目管理"一节），当前版本工作正常。

**Q：怎么临时加一个依赖试试，不写进 `pyproject.toml`？**
A：`pdm run pip install <包名>`（仅用于试验；确定要用就 `pdm add`）。
