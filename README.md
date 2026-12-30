# Meteor

一个**从零实现**的多智能体 harness（智能体框架）。

Meteor 是一个学习项目。目标不是做出一个流行的产品，而是把一个 agent harness 的完整体系亲手实现一遍：
循环、上下文装配、工具、权限、会话日志、多智能体、压缩、沙箱。

> **当前状态：M6（扩展与沙箱）已完成（2026-12-26）——第 2 级沙箱（macOS Seatbelt）、
> hooks、skills 与 MCP（只做 stdio、只做 tools）。**
> M5（可靠性）已完成——重试/退避/降级、预算三维度、中断清理、写前快照与撤销。
> 已具备最小循环与工具管道（M1 / M3）、会话落盘 / 恢复 / 分叉（M2）、上下文装配与压缩（M4）。
> 进度见 [docs/90-roadmap.md](docs/90-roadmap.md)。

## 它是什么

Meteor 让一个大语言模型（LLM）真正"动起来"：

- 模型本身只会续写文本，不能读文件、不能跑命令、也没有记忆；
- harness 负责在模型外面套一个循环：把对话重发给模型 → 执行模型请求的工具 → 把结果贴回对话 → 再问一次；
- Meteor 的特点是把**多智能体**当作一等公民：智能体是循环的参数，单智能体只是"树里只有一个节点"。

一句话概括设计：**取 Pi 的骨架、dsh 的日志观、OpenCode 的权限模型、Freehand 的可读性。**

## 文档

从 **[docs/README.md](docs/README.md)** 进入。那里有完整的文档地图和初学者阅读顺序。

## 开发

本项目用 [pdm](https://pdm-project.org/) 管理依赖，用 [uv](https://docs.astral.sh/uv/) 作为 pdm 的后端
（负责建虚拟环境和装包）。需要 Python 3.11 或更高版本。

```bash
pdm install        # 建虚拟环境并安装依赖
pdm run pytest     # 跑测试
pdm run meteor keys set default   # 把 API Key 存进系统钥匙串（不回显；ADR-0027）
pdm run meteor     # 启动终端 TUI（需要 TTY；无终端用 -p "任务"）
```

详细说明见 [docs/30-guide/development.md](docs/30-guide/development.md)。

## 目录

```
src/meteor/        源码（M0 测试台、M1 最小 harness、M2 会话日志、M3 工具管道与权限、
                   M4 上下文装配与压缩、M5 可靠性——重试/降级、预算、中断清理、写前快照与撤销，
                   M6 扩展与沙箱——第 2 级沙箱、hooks、skills、MCP，
                   M7 多智能体完整 / TUI，ADR-0027 密钥档案：
                   model / permission / tools / context / agent / app / session / testing
                   + sandbox / hooks / skills / mcp + credentials.py）
tests/             测试
docs/              文档体系
pyproject.toml     项目与依赖声明
pdm.toml           pdm 的项目级配置（启用 uv 后端）
```
