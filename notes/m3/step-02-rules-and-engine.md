# M3-2 · 权限规则与进程内判定器

> 生命周期：M3 阶段结束时删除。结论回写 `docs/20-design/decisions/0018-permission-and-approval.md`
> 与 `docs/20-design/boundary.md`。

> **状态：已完成**（2026-12-22）。落地：`permission/` 四个模块（paths / rules / engine / __init__）。
> 52 个测试；**发现并修掉一个真实缺陷**——规则 `allow` 原先排在 ask 之后，
> 等于永远不生效（用户以为配上了、实际没生效），已改为排在 ask 之前。
> 另修：`_first_rule_verdict` 的 verdict 用字面量类型，不再靠 `type: ignore`。

## 一、目标

写出**判定本身**：一个纯函数式的进程内模块，输入"这次操作要碰什么"，输出
`allow` / `deny` / `ask` 三者之一，外加一句人能读懂的理由。

## 二、依赖

M3-1（判定结论要能记账）。**不依赖**管道、写原语、前端——它谁都不认识，所以谁都能单独测它。

## 三、交付物

新建 `src/meteor/permission/`（当前不存在）：

- `paths.py`：路径规范化与包含判定——`resolve()` 后再比较（**防符号链接逃逸**）、
  `is_within(path, root)`、工作区 + 会话临时目录的边界判定；
- `rules.py`：`Rule(tool, action, prefix, verdict)` 与 `RuleSet`；
  从 `~/.config/meteor/permissions.toml` 读取——**与 `config.py` 的 `DEFAULT_CONFIG_PATH`
  同目录、同一套解析方式**（`tomllib`，D2），不另起 `XDG_CONFIG_HOME` 约定；
  **必须拒绝落在工作区之内的规则文件**——照抄 `session.py` 的 `_ensure_outside_workspace()`
  做法（`resolve()` 后看 `ws in resolved.parents`），不要另写一套；
  规则只有"工具名 + 动作 + 路径前缀"三个维度，不做正则、不做表达式；
  `verdict` **只接受 `allow` / `deny`**：写 `ask` 直接报错并说明"越界默认就是 ask，无需配置"（D2）；
  `prefix` 是**绝对路径目录前缀**，比较前 `resolve()`；`prefix = "/"` + `allow`
  这类"事实上关掉边界"的规则允许写，但构造时必须产生醒目警告（D2）；
- `engine.py`：`AccessRequest(tool_name, action, paths, hosts, opaque)` →
  `Decision(verdict, reason, targets)`；`PermissionEngine.decide()` 是**同步纯函数**，
  构造时读一次规则文件，之后不再做 I/O；
- `__init__.py`：只导出上面这些名字。

**宪法层硬编码在 `engine.py` 里，不受规则文件影响**：权限规则文件本身、会话日志目录、
harness 凭证、harness 源码树——命中即 `deny`，且理由里写明"即使批准也不做"。

**优先级**：宪法层 deny > 规则 deny > ask（越界可批准） > allow（边界内）。
**三档模式**（`Boundary.mode`，此前定义了没人用）在这里第一次生效：
`read-only` 下写操作一律 deny；`danger-full-access` 跳过路径判定但**跳不过宪法层**。

### 临时目录从哪来（需要先确认）

能力边界写的是"工作区 + 一个会话私有的临时目录"都在边界内，但**当前代码里没有这个临时目录**——
`session.py` 只管会话日志目录（`$XDG_STATE_HOME/meteor/sessions/<id>/`，宪法层，
模型**不许**碰）。M3-2 要先定一个 `session_tmp_dir()`（建议 `$XDG_STATE_HOME/meteor/tmp/<session_id>/`，
权限 `0o700`，同样必须在工作区之外），并把它写进 ADR-0018。
**不要复用会话日志目录当临时目录**——那是宪法层。

## 四、验收标准

- 边界内（工作区 + 会话临时目录）的读/写/执行 → `allow`，**零 ask**（最高验收标准 2）；
- 工作区外路径 → `ask`，`targets` 是**规范化后的具体值**，不是目录；
- `~/.ssh/id_rsa`、规则文件自身、会话日志目录、harness 源码树 → `deny`，且改规则文件也救不回来；
- **符号链接逃逸被拦**：`workspace/link -> ~/.ssh`，读 `workspace/link/id_rsa` 判 `ask`/`deny`，
  绝不判 `allow`（这条单独一个用例）；
- `read-only` 模式下写操作 deny；`danger-full-access` 下宪法层仍 deny；
- 规则文件写 `verdict = "ask"` → 报错并说明原因，不是静默忽略；
- `prefix = "/"` + `allow` → 允许但产生警告，警告内容能被启动提示读到；
- 规则文件在工作区内 → 构造时抛错；规则文件缺失 → 用内置默认规则，不报错；
- 规则文件写错（未知字段、未知 verdict）→ 报错并指出哪个键，不静默忽略；
- **`decide()` 不做 I/O**：构造后拔掉规则文件路径（`monkeypatch` 让 `open` 抛错），
  判定仍能跑——否则"判定在进程内"只是说法；
- **`Tool` 构造期校验 `path_args`**（D3）：声明里的路径参数名不在 `parameters.properties` 里
  → 抛错。参数名一改就静默失去路径信息，那是漏洞不是瑕疵；
- 架构守卫新增两条：`permission/` 只允许导入 `meteor.types`（可加 `meteor.cancel`）；
  `permission/` 不得导入 `tools` / `agent` / `app` / `model` / `context`。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 规则语言越长越难审计 | 只支持三个维度；想写正则的冲动一律拒绝 |
| 判定器自己出 bug = 工具全废 | 保持同步、无 I/O、无全局状态；测试覆盖每条分支 |
| 路径比较在 Windows 上大小写不敏感 | 第一天起统一 `pathlib` + `resolve()`；跨平台用例用 `monkeypatch` 模拟平台字符串 |
| "边界内零打扰"被规则写坏 | 默认规则集只含宪法层；测试断言默认规则下工作区操作零 ask |
| 判定与执行之间存在 TOCTOU 窗口 | 第 1 级消不掉，**在 ADR-0018 里诚实写明**，不假装没有 |
| 临时目录没定义就开工 | 先在 ADR-0018 定下来再写代码；不要复用会话日志目录 |
