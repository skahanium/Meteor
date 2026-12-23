# M3-6 · `bash` 收窄：不给子进程不该有的东西

> 生命周期：M3 阶段结束时删除。结论回写 `docs/20-design/boundary.md` 的"① 收窄"一节与
> `docs/20-design/decisions/0007-sandbox-stages.md`。

> **状态：已完成**（2026-12-22）。落地：`shell.py` 新增 `child_env()`（白名单 + 敏感变量族双保险）、
> `bash.py` 显式传 `env=`、`app/banner.py` 诚实启动横幅。
> 新增 25 个测试（含真实子进程 `env` 验证）。
> **反向验证**：去掉 `env=` 后 2 个测试立刻变红。
> **已知局限写进文档**：传 `HOME` 就等于保留读 `~/.ssh` 的能力，第 1 级防不住。

## 一、目标

落地拦截第 1 级（ADR-0007）：**子进程拿不到的东西就用不了**。
这不是"检查后拦截"，是"根本没给"——所以它不需要操作系统强制，是 M3 最可靠的一道。

## 二、依赖

M3-3（管道能记账）。与 M3-5、M3-7 互不依赖，可互换顺序。

## 三、交付物

### 1. `src/meteor/tools/shell.py`

**注意接口形状**：`spawn_kwargs()` 返回的是 `create_subprocess_exec(**kwargs)` 的参数，
它**不含 `env`**——现在子进程继承的是 harness 的**全部**环境变量。
所以收窄必须新增一个 `child_env()` 方法（`ShellProvider` 协议加一条），
再由 `bash.py` 显式传 `env=provider.child_env()`。这条不改，测试会发现环境变量一个没少。

- `child_env()`：白名单——`PATH`、`HOME`、`LANG`/`LC_ALL`、`TMPDIR`、`TERM`、平台必需项；
  其余一律不传（**白名单，不是黑名单**——黑名单永远漏）；
- 显式剔除已知敏感变量族（`DEEPSEEK_API_KEY`、`METEOR_*`、`AWS_*`、`GITHUB_TOKEN`、
  `SSH_AUTH_SOCK` 等），即使它们出现在白名单里也剔除；
- `cwd` 固定为工作区（`bash.py` 已有 `cwd=ctx.workspace`，保持不变）；
  `stdin=DEVNULL` 保持不变（M1 已有，防抢占终端）。

### 2. `src/meteor/tools/bash.py`

- `bash` 声明 `ToolAccess(action="exec", opaque=True)`——**诚实承认无法静态解析命令**，
  不做字符串匹配假装能防绕过（ADR-0016 的明确立场）；
- 记 `SideEffectEvent(kind="process_spawn", target=<命令行摘要>)`；
- 判定：边界内 → allow；`read-only` 模式 → **每条命令 ask**（D1：第 1 级保证不了"只读"，
  deny 只是"更没用"不是"更安全"——只读模式连 `ls` / `git status` / 跑测试都做不了；
  把"这条命令是否只读"交给人判断是诚实而不是装饰）；需要越界 → 走 M3-7 的
  `grant_paths` / `grant_hosts`。

### 3. 诚实性（这是这一步的验收重点）

第 1 级**保证不了**子进程不读 `~/.ssh`——只要传了 `HOME`，它就有这个能力。
启动提示、工具说明书、ADR 三处都要写明"当前处于第 1 级，只做收窄；
`bash` 子进程仍以用户身份运行"。M6 的降级提示逻辑从这里起步。

## 四、验收标准

- **子进程环境里没有 API key**：起一个 `env` 命令，断言输出里不含
  `DEEPSEEK_API_KEY` / `METEOR_API_KEY` / `AWS_SECRET_ACCESS_KEY`
  （用 `monkeypatch.setenv` 注入假值再断言）；
- 白名单变量都在（`PATH` / `HOME` 不丢，否则一半命令跑不起来）；
- 未在白名单里的自定义变量不会传进去；
- **两个 provider 都要覆盖**：`PosixBashProvider` 与 `WindowsPowerShellProvider`
  各一条用例（Windows 分支用 `monkeypatch` 模拟平台字符串，M2-3 已有此做法）；
- `cwd` 确实是工作区（`pwd` 断言）；
- `read-only` 下 `bash` 走 **ask**（不是 deny）：有 `Approver` 时能批准，无 `Approver` 时
  立即拒绝且会话继续——两条路径各一个用例；
- 只读模式下批准后**写原语仍被 deny**（D1 的硬约束不能靠 `bash` 申请绕过）；
- **启动提示与实现一致**：断言提示文本里出现"第 1 级"字样，
  与 `Boundary.mode` / 实际是否启用沙箱不矛盾（防止"以为有沙箱其实没有"）；
  当前档位（`read-only` / `workspace-write` / `danger-full-access`）也要出现在启动横幅里
  ——`danger-full-access` 是合法档位，诚实提示比禁止更符合原则 3（D2）。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 只改了 `spawn_kwargs()` 以为收窄了 | `spawn_kwargs` 不含 `env`；必须新增 `child_env()` 并在 `bash.py` 显式传 |
| 剔太狠，工具链跑不起来 | 白名单 + 平台必需项；用真实命令（`git`、`python -V`）冒烟 |
| 剔太松，等于没做 | 白名单而非黑名单；敏感变量族单独断言 |
| 让人误以为 `bash` 被"管住了" | 启动提示、工具说明书、ADR 三处写明第 1 级的边界；`opaque=True` 是代码里的诚实标注 |
| Windows 环境变量大小写 | 用 `os.environ` 语义比较，Windows 上大小写不敏感 |
