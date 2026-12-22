# M2-3 · 会话身份与目录约定

> 生命周期：M2 阶段结束时删除。结论回写 `docs/20-design/decisions/0017-session-storage-and-fork.md`。

## 一、目标

给"一份日志"一个稳定身份和固定的家，并保证它在工作区之外（宪法层硬约束）。

## 二、依赖

M2-2 的 `FileSessionLog`。

## 三、交付物

新增 `src/meteor/session.py`：

- `SessionInfo(session_id, path, created, model, workspace, log_version)`；
- `default_state_dir()`：POSIX 用 `$XDG_STATE_HOME`（默认 `~/.local/state`），
  Windows 用 `%LOCALAPPDATA%`；其余走 `meteor/sessions/`；
- `new_session(*, model, workspace) -> SessionInfo`：`session_id` 用时间戳 + 随机后缀（排序即时间序）；
- `session_path(id)` / `load_session(id)` / `list_sessions()`（按创建时间倒序）；
- `session.json`：与 `events.jsonl` 同目录，记录 `model` / `workspace` / `created`，供 `--resume` 恢复配置；
- **目录权限**：POSIX 上 `chmod 0o700`（会话日志是宪法层，只有本人可读写）；Windows 走 ACL（留接口 + 降级提示）。

## 四、验收标准

- `new_session()` 创建的目录权限为 `0o700`（POSIX 断言）；
- `list_sessions()` 按创建时间倒序；
- **用断言锁死"日志不在工作区内"**：`session.path` 不在 `workspace` 之下；
- 跨平台路径用 `pathlib`；Windows 分支用 `monkeypatch` 模拟平台字符串测路径拼接；
- `load_session()` 对不存在的 id 抛带 id 的清晰错误。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 日志被误放进工作区 | 测试断言 + ADR-0017 写明理由 |
| 多项目共用状态目录 | `list_sessions()` 支持按 `workspace` 过滤 |
| Windows 权限语义不同 | 轻层跨平台：留接口 + 明确降级提示，不假装等价 |
