# 配置项参考

> 状态：索引（M6-13 收尾补上；此前只有 [events.md](events.md)）

这一页是 `config.toml` 的**字典**：每个配置项是什么类型、默认值多少、非法值怎么报错、
能不能用环境变量或命令行覆盖。实现全在 `src/meteor/config.py`（`load_config` 与
`_parse_*`），本页只做索引。

## 加载顺序与位置

优先级从高到低：**CLI 参数 > 环境变量 > 配置档案 > TOML 配置文件 > 默认值**。

- 默认路径 `~/.config/meteor/config.toml`（`DEFAULT_CONFIG_PATH`）；**不存在就静默跳过**；
- `--config <路径>` 指定时**文件必须存在**，否则启动报错（退出码 2）；
- `METEOR_*` / `DEEPSEEK_API_KEY` 环境变量见下表"环境变量"列；
- 三条注记（**顶层键没有未知字段校验**、三段扩展配置只能从 TOML 读、`Config.source_path`
  不是配置项）见[第六节](#六三条必须知道的注记)；
- **配置档案（ADR-0027）**：`meteor keys` / TUI `/keys` 管理的命名档案（名字 + 密钥 + 可选
  `base_url` / `model`）只参与 `api_key` / `base_url` / `model` 三项的解析（顺序见下）；
  `--profile <名字>`（或 `METEOR_PROFILE`）临时选择档案而不改 `active`；实际来源记在
  `Config.api_key_source`（`cli` / `env` / `profile` / `config` / 空串）。

### 配置档案（`meteor keys` / `/keys`，ADR-0027）

- 档案元信息存在 `~/.config/meteor/keys.toml`（`METEOR_KEYS_PATH` 可覆盖）——**不是
  `config.toml` 的新顶层键**，`[[profiles]]` 只存名字、`storage`、`base_url`、`model`、
  指纹与更新时间；`api_key` 的优先级是 **CLI `--api-key` > `METEOR_API_KEY` >
  `DEEPSEEK_API_KEY` > 配置档案 > `config.toml api_key`**，`base_url` / `model` 同理在
  环境变量与 `config.toml` 之间插入档案值（档案未给该字段则回落到 `config.toml`）。
- 密钥默认写系统钥匙串（macOS `/usr/bin/security`，其他平台 `keyring` 库）；钥匙串不可用
  或 `--storage file` 时回退到 `keys.toml` 的 `[secrets]` 表（`0600`、原子写、拒绝符号
  链接；权限过宽时拒绝读取并提示 `chmod 600`；**明文、不是加密**）。`METEOR_KEY_BACKEND`
  （`auto` / `keyring` / `file`）可全局覆盖存储选择。
- CLI：`meteor keys list` / `set <名字> [--base-url] [--model] [--storage] [--activate]
  [--from-stdin]` / `use <名字>` / `remove <名字> [--yes]`；TUI：`/keys`、`/keys set`
  （密码输入框不回显）、`/keys use`（空闲时热切换，下一条消息生效）、`/keys remove`。
- 宪法层保护：默认 `keys.toml` 在 `CONSTITUTIONAL_TARGETS` 里；`wire_permissions` 还会把
  实际路径（含 `METEOR_KEYS_PATH` 覆盖值）加进 `constitutional_extra`，模型与沙箱都碰不到。

## 一、顶层键

| 键 | 类型 | 默认值 | 校验（非法即启动报错） | 环境变量 | CLI |
|---|---|---|---|---|---|
| `api_key` | str | `""` | 无（远端端点缺它会在启动时另行报错）；`repr` 不显示；明文或 `--api-key` 生效时启动警告 | `METEOR_API_KEY` → `DEEPSEEK_API_KEY` → 配置档案（ADR-0027） | `--api-key`（不推荐，会进进程列表） |
| `base_url` | str | `https://api.deepseek.com/v1` | 结尾 `/` 会被去掉 | `METEOR_BASE_URL` → 配置档案 | `--base-url` |
| `model` | str | `deepseek-chat` | 无 | `METEOR_MODEL` → 配置档案 | `--model` |
| `workspace` | str → Path | `.` | `expanduser().resolve()`；目录不存在时启动另行报错 | `METEOR_WORKSPACE` | `--workspace` |
| `max_steps` | int | `30` | 必须 `> 0`（`max_steps 必须大于 0`） | `METEOR_MAX_STEPS` | `--max-steps` |
| `timeout` | float | `60.0` | 必须是有限且 `> 0` 的秒数（拒绝 `nan` / `inf`） | `METEOR_TIMEOUT` | `--timeout` |
| `harness_role` | str | `user_prefix` | 只能 `user_prefix` / `developer` | `METEOR_HARNESS_ROLE` | — |
| `max_output_chars` | int \| 省略 | 省略 = 按输出类型自动分档（M4-6） | 给值时必须 `> 0` | — | `--max-output-chars`（仅 CLI 覆盖） |
| `retry_max_attempts` | int | `3`（含第一次；`1` = 关闭重试） | 必须 `>= 1` | `METEOR_RETRY_MAX_ATTEMPTS` | `--retry-max-attempts` |
| `retry_base_delay` | float | `0.5`（**拍的**） | 有限且 `>= 0` | `METEOR_RETRY_BASE_DELAY` | `--retry-base-delay` |
| `fallback_models` | 字符串数组 | `()`（不降级） | 每项必须是非空字符串；空串报 `fallback_models 不能包含空字符串` | `METEOR_FALLBACK_MODELS`（逗号分隔） | `--fallback-model`（可重复） |
| `max_tokens` | int \| 省略 | 省略 = 不启用 | `bool` 直接拒；必须可 `int()` 且 `> 0` | `METEOR_MAX_TOKENS` | `--max-tokens` |
| `max_cost` | float \| 省略 | 省略 = 不启用（**需完整价目表才生效**） | `bool` 直接拒；有限且 `> 0`（元） | `METEOR_MAX_COST` | `--max-cost` |

`max_tokens` / `max_cost` 是**会话累计**上限，从日志重算；命令行显式给过的上限会记进
`session.json`，恢复 / 分叉时沿用（见 [ADR-0019](../20-design/decisions/0019-retry-fallback-budget.md)）。

## 二、`[pricing]`（价目表，单位：**每百万 token**）

| 字段 | 类型 | 默认 | 校验 |
|---|---|---|---|
| `input` | number | 省略 | 非 `bool`；有限；`>= 0` |
| `cached` | number | 省略 | 同上 |
| `cache_creation` | number | 省略 | 同上 |
| `output` | number | 省略 | 同上 |

- 未知字段报错：`pricing 含未知字段：…（可用：input、cached、cache_creation、output；单位每百万 token）`；
- 非表报错；缺项**不报错**——`max_cost` 自然不生效（启动时会提示"成本上限已设置但价目表缺失或不完整"）。

## 三、`[skills]`（技能目录，M6-8）

| 字段 | 类型 | 默认 | 校验 |
|---|---|---|---|
| `dir` | str | 省略 = `<state_dir>/skills` | 必须是非空字符串 |

- 未知字段报错（可用：`dir`）；非表报错；
- **"必须在工作区之外"不在这里校验**——装载时与**每次 `load_skill`** 都会再校验一次
  （目录可能被换成符号链接），目录权限要求 `0o700`。见 [原理 07](../10-concepts/07-extension-points.md)。

## 四、`[[hooks]]`（钩子，M6-7）

表数组，每个钩子一条：

| 字段 | 类型 | 必填 | 校验 |
|---|---|---|---|
| `name` | str | 是 | 非空；**同一 `point` 下必须唯一** |
| `point` | str | 是 | 只能是 `before_request` / `permission` / `after_turn` |
| `kind` | str | 是 | 只能是 `observer` / `gate`；**`gate` 不能挂在 `after_turn`**（那个点没有可拒绝的操作） |
| `entry` | str | 是 | 必须是 `包.模块:属性` 形式的 Python 可导入路径；**不接受 shell 命令入口** |
| `timeout` | number | 否 | 非 `bool`；有限；`> 0`（缺省用注册表的 5 秒，**拍的**） |

- 未知字段报错（可用：`name`、`point`、`kind`、`entry`、`timeout`）；不是数组报错；
- 这里**只做结构校验**。入口导入、**配置文件必须在工作区之外**、**入口模块必须在工作区之外**
  三条在 `app/hooks_wiring.py`——任一不满足即启动报错（退出码 2），不跳过、不默认放行。

## 五、`[[mcp]]`（MCP 服务器，M6-12）

表数组，每台服务器一条。**只做 stdio、只做 tools**。

| 字段 | 类型 | 必填 | 校验 |
|---|---|---|---|
| `name` | str | 是 | 非空；**不能含空格或逗号**（会毁掉 `mcp__<server>__<tool>` 命名空间）；全局唯一 |
| `command` | 字符串数组 | 是 | 非空数组，每项非空（如 `["python", "-m", "my_mcp_server"]`） |
| `env` | 表（str → str） | 否 | 键值都必须是字符串；**在白名单收窄之后叠加**（是"你给的"，不是默认给它的） |
| `allowed_tools` | 字符串数组 | 否 | 每项非空；缺省 = 注册该服务器的全部工具 |
| `timeout` | number | 否 | 非 `bool`；有限；`> 0`（缺省用客户端默认 30 秒，**拍的**） |
| `tools` | 表数组 `[[mcp.tools]]` | 否 | 见下 |

`[[mcp.tools]]`——给某个工具**显式**声明路径语义（不写的工具保持 opaque 默认）：

| 字段 | 类型 | 必填 | 校验 |
|---|---|---|---|
| `name` | str | 是 | 非空；同一服务器内唯一；必须是该服务器真的提供的工具 |
| `action` | str | 否（默认 `read`） | 只能是 `read` / `write` / `exec` |
| `path_args` | 字符串数组 | 是 | **非空**；每个名字必须存在于服务器给的 `inputSchema` 里 |

- **默认 opaque**（`ToolAccess(action="unknown", opaque=True)`）：判定只能 ask / deny——
  "看起来只读"不是放行的理由。要免批只有映射 `path_args` 这一条路；
- **连接失败不致命**：记 `mcp_server` 事件（`ok=false`）+ 横幅说明，会话继续；
  **工具装载失败致命**（schema 用了校验器不认识的关键字 / `path_args` 写错 / 重名 → 退出码 2）；
- 服务器子进程与 `bash` 同类：`child_env` 白名单收窄 + `policy_for` 沙箱包装。

## 六、三条必须知道的注记

1. **顶层键没有未知字段校验。** `[pricing]` / `[skills]` / `[[hooks]]` / `[[mcp]]` /
   `[[mcp.tools]]` 五处都有未知字段报错，**只有顶层没有**——把 `max_steps` 拼成
   `max_step` 会静默走默认值 30，不会报错。
2. **`[[hooks]]` / `[skills]` / `[[mcp]]` 只能从 TOML 读**——没有 CLI 覆盖，也没有环境变量通道。
   其余 13 个顶层键都有 CLI 覆盖，其中 12 个还有环境变量（`max_output_chars` 只有 CLI）。
3. `Config.source_path` **不是配置项**：它是"本次实际读取的配置文件路径"，装载钩子时用它做
   "配置文件必须在工作区之外"的校验。

## 七、一个把所有扩展点都用上的例子

```toml
model = "deepseek-chat"
max_steps = 30

[pricing]
input = 2.0
cached = 0.2
output = 8.0

[skills]
dir = "~/.config/meteor/skills"

[[hooks]]
name = "no-secret-writes"
point = "permission"
kind = "gate"
entry = "my_hooks.secrets:deny_secrets"
timeout = 2.0

[[hooks]]
name = "audit-log"
point = "after_turn"
kind = "observer"
entry = "my_hooks.audit:record"

[[mcp]]
name = "files"
command = ["python", "-m", "files_mcp"]
env = { FILES_ROOT = "/data" }
allowed_tools = ["read_file", "list_dir"]
timeout = 20.0

  [[mcp.tools]]
  name = "read_file"
  action = "read"
  path_args = ["path"]
```

## 八、M7 没有新增配置项（2026-12-29）

M7（多智能体、两档写隔离、TUI、自造工具 L2、第 3 级接口）**一个配置键都没加**——这是有意的：

- **两档写隔离**由父在 `delegate` 的 `spec.boundary.write_isolation` 里显式申请（默认私有目录），
  是**模型侧的工具参数**，不是用户配置；档位不超过父的边界。
- **自造工具 L2 的上限与淘汰**（每会话 20 个、连续 6 轮未调用摘除）是**拍的常量**
  （`agent/self_built.py`），不是配置——真要调先改代码并补用例，不给"悄悄调大上限"的入口。
- **待批准队列 / 事件泵**是前端行为，没有可配置项；无 TTY 时只有 `-p` / `--json` 两条出路。
- **第 3 级隔离**只有接口（`sandbox/isolation.py`），**没有实装**，因此没有可配置的后端选择；
  探测到的候选后端只报告、不启用。

结论：想调 M7 的行为，目前只能改代码或改 `delegate` 的工具参数——没有新的配置文件入口。
**唯一的例外是树级预算**（M7-4）：没有显式给 `tree_budget` 时，整棵树的总量就是根的
`spec.budget`，也就是既有的 `max_tokens` / `max_cost`（`config.toml` 或 `--max-tokens` /
`--max-cost`）——它不是新键，但确实沿用旧键管着整棵树。

## 九、API Key 配置档案不在 `config.toml` 里（ADR-0027，2026-12-30）

密钥系统**也没有给 `config.toml` 加新顶层键**：命名档案与回退密钥存在独立的
`~/.config/meteor/keys.toml`（`METEOR_KEYS_PATH` 可覆盖），由 `meteor keys` 子命令与 TUI
`/keys` 管理，密钥默认进系统钥匙串。`config.toml` 的 `api_key` 仍然兼容（但启动会提示
迁移），优先级与档案叠加规则见上文「加载顺序与位置」。

## 相关

- [事件类型字典](events.md)
- [调试指南](../30-guide/debugging.md)（查 hooks / 技能 / MCP / API Key 问题各一节）
- [ADR-0018 · 权限判定、规则文件与审批接缝](../20-design/decisions/0018-permission-and-approval.md)
- [ADR-0021 · 扩展点](../20-design/decisions/0021-extension-points.md)
- [ADR-0022 · 第 2 级沙箱](../20-design/decisions/0022-sandbox-level-2.md)
- [ADR-0027 · API Key 存储与配置档案](../20-design/decisions/0027-api-key-storage.md)
