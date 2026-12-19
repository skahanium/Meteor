# ADR-0010：用 pdm 管理项目，uv 作后端

> 状态：已定稿
> 日期：2026-12-19

## 背景

需要一个 Python 项目管理工具，负责：依赖声明、虚拟环境、锁版本、跨平台安装。

## 考虑过的方案

1. **uv 单独用**：速度极快，功能齐全。但项目方指定用 pdm。
2. **pdm 单独用**：功能全，但装包速度不如 uv。
3. **pdm 管理 + uv 后端**：pdm 负责项目声明和工作流，
   虚拟环境创建与装包交给 uv。

## 决定

选方案 3。

`pyproject.toml` 里声明依赖和构建后端；`pdm.toml` 里启用 uv：

```toml
use_uv = "true"

[venv]
backend = "uv"
```

常用命令：

```bash
pdm install          # 建虚拟环境 + 装依赖
pdm add <包名>        # 加依赖
pdm run pytest       # 在项目环境里跑命令
pdm run meteor       # 跑本项目
```

## 理由

- pdm 的声明式工作流清晰，适合学习者理解依赖管理；
- uv 作为后端提供速度，pdm 官方支持这种组合；
- 两者都是跨平台的纯 Python/二进制方案，不会给 Windows 添麻烦。

## 代价

- pdm 的 uv 集成标注为实验性，uv 大版本更新时可能出问题
  （实测当前组合 pdm 2.29.8 + uv 0.11.2 工作正常）；
- 多了一个配置文件 `pdm.toml`，需要知道它的存在。

## 相关

- [开发指南](../../30-guide/development.md)
