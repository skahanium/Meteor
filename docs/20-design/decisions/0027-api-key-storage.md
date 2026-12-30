# ADR-0027：API Key 存储与配置档案（系统钥匙串为主、0600 文件回退）

> 状态：已定稿
> 日期：2026-12-30

## 背景

到 M7 为止，API Key 只有三条原始通道：`~/.config/meteor/config.toml` 的明文
`api_key`、环境变量（`METEOR_API_KEY` / `DEEPSEEK_API_KEY`）与命令行 `--api-key`
（会出现在 `ps` 的进程列表里）。`Config` 的默认 `repr` 还会把 `api_key` 打印出来；
没有命名多 Key、没有切换入口、没有 TUI 设置界面；`config.toml` 的权限位也不检查。

使用者（尤其是一台机器上要切换多个端点 / 多个 Key 的开发者）需要一个**默认安全、
跨平台、可审计、TUI 与 CLI 都能管理**的密钥系统——这也是绝大多数 agent 工具都会做好的
基础设施。

## 考虑过的方案

1. **只加密 `config.toml`**：用一个主密码派生密钥做对称加密。
   结论：主密码放哪儿、忘密码怎么办、每次启动都要解锁——学习成本与使用摩擦都高；
   而且多数桌面环境已经有系统钥匙串。
2. **只放环境变量 / `.env`**：简单，但 `.env` 也是明文；切换多个 Key 只能改 shell。
   结论：作为**最高优先级的临时覆盖**保留，不作为存储主体。
3. **只存系统钥匙串（keyring）**：最安全，但 Linux 无 Secret Service、Windows 无
   Credential Manager、SSH 会话与容器里钥匙串不可用时直接不可用。
   结论：作为**主存储**，但需要回退。
4. **系统钥匙串为主 + `0600` 文件回退 + 命名配置档案 + CLI/TUI 管理**（选中）。

## 决定

选方案 4。

### 存储

- **命名配置档案（profile）**：`name + secret + 可选 base_url + 可选 model`，支持多档案
  与 `active` 切换；`active` 档案在未显式指定时生效。
- **系统钥匙串为主**：macOS 用 `/usr/bin/security`（写入时用 `-T <当前解释器>` 与
  `-T /usr/bin/security` 信任两者，之后读取不再反复弹授权框；密码通过伪终端提示输入，
  **绝不进 argv**），其他平台用 `keyring` 库（Windows Credential Manager / Linux
  Secret Service）。条目：service `meteor`、account `api_key:<profile>`。
- **`0600` 文件回退**：钥匙串不可用时（或显式要求 `--storage file`）写
  `~/.config/meteor/keys.toml` 的 `[secrets]` 表。创建即 `0600`、原子写入
  （同目录临时文件 → `fsync` → `os.replace`）、拒绝符号链接；POSIX 上读取时若权限位含
  group/other 位或属主不是当前用户，**报错并提示 `chmod 600`**，不静默读取。Windows
  依赖用户 ACL（不做 mode 检查）。
- **元信息与密钥分离**：`keys.toml` 的 `[[profiles]]` 只存名字、`storage`、`base_url`、
  `model`、指纹（sha256 前 8 位）与更新时间；钥匙串档案的密钥**不落进文件**。
- **`auto` 模式的回退是诚实的**：回退时返回原因，CLI / TUI 显示「系统钥匙串不可用，已回退
  到 0600 文件（明文存储，不是加密）」。显式 `--storage keyring` 失败即报错、不静默降级；
  回退文件**不是加密存储**，这一点写进文档与界面。

### 优先级与集成

- `api_key`：CLI `--api-key` > `METEOR_API_KEY` > `DEEPSEEK_API_KEY` > **配置档案** >
  `config.toml api_key` > `""`；`base_url` / `model` 同理在环境变量与 `config.toml` 之间
  插入配置档案。实际来源记在 `Config.api_key_source`（`cli` / `env` / `profile` /
  `config` / 空串）。
- `Config.api_key` 与 `ProfileSettings.api_key` 都设 `repr=False`；错误消息绝不包含密钥。
- 启动时若 `api_key` 来自 `config.toml` 明文或 `--api-key`，输出警告（迁移到
  `meteor keys set` / 环境变量）。
- `--profile <名字>`（或 `METEOR_PROFILE`）临时选择档案而不改 `active`；指定不存在的档案
  退出码 2。`--list-sessions` / `--list-hooks` / `--undo-*` 等早退路径**不解析密钥、
  不碰钥匙串**。

### 入口

- **CLI `meteor keys`**（在正常 argparse 之前路由，不加载配置、不建会话）：
  `list` / `set <名字> [--base-url] [--model] [--storage auto|keyring|file] [--activate]
  [--from-stdin]` / `use <名字>` / `remove <名字> [--yes]`。交互终端用 `getpass`
  不回显读取；`--from-stdin` 供脚本 / CI。
- **TUI `/keys`**：`/keys [list]`、`/keys set <名字> [flags]`（进入**密码捕获态**：
  输入框切到 `password=True`，不回显；Esc 或 Ctrl-C 取消；密钥不进通知区与命令历史）、
  `/keys use <名字>`（**空闲时热切换**：重建整棵树的模型栈，下一条消息生效；轮次运行中
  拒绝）、`/keys remove <名字> --yes`（拒绝删除当前 active 档案）。
- 热切换通过 `replace_model_stack` 完成：新建 `ModelStack` 绑定根，后代里原本是
  `ModelStack` 的节点用 `with_agent` 重建包装链（保留各自的事件 recorder），`spec.model`
  随档案的显式 `model` 更新；成功后关闭旧栈，失败保持旧栈。不改 `session.json` 的 model
  记录（与 `config.toml` 的 model 不覆盖恢复会话 model 的既有语义一致）。

### 安全与边界

- **宪法层**：`CONSTITUTIONAL_TARGETS` 增加默认 `~/.config/meteor/keys.toml`；
  `wire_permissions` 每次装配都把**实际** keys 路径（含 `METEOR_KEYS_PATH` 覆盖值）加进
  `constitutional_extra`——判定器拒绝模型读写，派生子引擎自动继承，第 2 级沙箱策略通过
  `engine.constitutional_extra` 同步拒绝。
- 测试隔离：`tests/conftest.py` 的 autouse 夹具把 `METEOR_KEYS_PATH` 指到临时目录并设
  `METEOR_KEY_BACKEND=file`，任何测试都不碰真实 `~/.config/meteor/keys.toml` 与系统钥匙串；
  钥匙串行为用注入的假后端测试。

## 理由

- 系统钥匙串是操作系统提供的、按登录会话解锁的凭证库——比任何自造加密方案更省事、
  更不易出错；`-T` 信任当前解释器把"开发时每次都要输密码 / 指纹"的摩擦降到一次写入。
- 文件回退保证 SSH / 容器 / 无桌面环境仍然可用，且安全属性（0600、原子写、拒绝符号链接、
  权限过宽即报错）与项目里会话日志 / 快照的既有约定一致。
- 命名档案把"换端点 + 换 Key + 换默认模型"打包成一次切换，CLI 与 TUI 共用同一套存储与
  校验；密钥捕获在 TUI 里用密码输入框，不落通知区、不进日志。
- 宪法层保护让模型既读不到 `keys.toml` 也改不了它——否则回退文件里的明文密钥与档案
  元信息（端点、模型）会成为提示注入的现成目标。

## 代价

- **macOS 首次读取仍可能弹授权框**：`-T` 信任当前解释器与 `security` 自身，但系统在
  某些情况下（钥匙串被重锁、条目由别的进程创建）仍会询问一次；点「始终允许」即可。
  `security` 的 `-U` 在已有条目上可能卡在授权提示，所以写入采用"先删旧条目、再添加"
  （删除是幂等的）。
- **回退文件是明文**：`0600` 只防其他用户，不防同用户的进程与 root；文档与回退提示都
  如实说明"不是加密"。
- **热切换不改 `session.json`**：档案的 `model` 只影响本次进程内的模型栈与 `spec.model`，
  重启后仍以会话记录为准。
- 多一个运行时依赖 `keyring`（纯 Python，惰性导入；未安装也不崩溃，走文件回退）。
- `--profile` / 环境变量 / `config.toml` 与档案的叠加规则多了一层，文档需要讲清楚优先级。

## 相关

- [ADR-0003](0003-python-and-dependencies.md)（依赖表加入 `keyring`）
- [ADR-0018](0018-permission-and-approval.md)（宪法层与 `constitutional_extra`）
- [ADR-0022](0022-sandbox-level-2.md)（第 2 级沙箱同样看不见宪法层目录）
- [ADR-0025](0025-tui-frontend.md)（TUI 命令与通知区）
