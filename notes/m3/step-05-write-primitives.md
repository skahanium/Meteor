# M3-5 · 结构化写原语 `write_file` / `edit_file`

> 生命周期：M3 阶段结束时删除。结论回写 `docs/10-concepts/03-tools.md`、
> `docs/20-design/decisions/0016-core-tool-surface.md`（原语表补齐）与
> `docs/20-design/overview.md`（目录结构）。

## 一、目标

补齐 ADR-0016 承诺的写原语。它们的价值不在"能写文件"（`bash` 早就能），
而在于**给判定、M4 标记、M5 快照提供精确的结构化支点**：路径是参数，不是猜出来的。

## 二、依赖

M3-3（管道已能判定）。**必须在判定之后落地**——先放行再补边界等于没有边界。

## 三、交付物

- `src/meteor/tools/write_file.py`：`write_file(path, content)`，整文件写入；
- `src/meteor/tools/edit_file.py`：`edit_file(path, old_string, new_string, replace_all=false)`，
  唯一匹配才改，多处匹配报错并给出出现次数与行号（让模型自己收窄），不做模糊替换；
- 两者都声明 `ToolAccess(action="write", path_args=("path",))`；
- 结果 `metadata` 记**规范化后的 `Path`**（不是 `str`——M2-1 的类型标签就是为这个准备的）、
  写入前后的字节数；`edit_file` 额外记被替换的行号区间；
- 写成功时由管道记一条 `SideEffectEvent(kind="file_write" | "file_edit", target=..., reversible=False)`
  （`reversible` 留给 M5 的快照/undo）；
- 注册进 `create_builtin_registry()`，**注册顺序固定**（说明书前缀抖动会打掉缓存）。

## 四、验收标准

- 两个工具的路径**必须用判定返回的规范化路径**，工具自己不 `resolve()`
  （`read_file` 现在是自己在 `_resolve_path()` 里 resolve 的——写原语要改成用判定给的路径，
  **两者不一致就是判定与执行各算各的**，这条单独一个用例）；
- 工作区内写 → 零审批；工作区外写 → `ask`，越界被拒时文件**一个字节都没变**
  （用写入前后的文件哈希断言）；
- `edit_file` 多处匹配 → 报错且文件不变；`old_string` 不存在 → 报错且文件不变；
- `read-only` 模式下写操作一律 **deny**，且**不开放申请通道**（D1：
  "只读"是人设的硬约束，模型不能靠申请绕过——`bash` 在只读模式下是 ask，写原语不是）；
- 写的是二进制 / 超大内容 → 可读错误，不静默截断（截断是 M4 的事）；
- 失败路径**不留半截文件**：先写临时文件再原子替换（或失败即清理），有专门用例；
- `metadata["path"]` 落盘再读回仍是 `Path`（复用 M2-1 的往返测试思路）；
- **说明书成本实测**：新增两个工具后首轮输入 token 的增长，用 M0 抓包量一次并记进
  [原理 02](../../docs/10-concepts/02-context-assembly.md)。原理 02 已实测过"两个原语的说明书
  占首轮输入 token 的 79%"——再加两个必须重新量，否则这个结论就过期了。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 写原语先落地、判定后补 | 依赖顺序写死在计划里；验收包含"越界写被拒且文件不变" |
| `edit_file` 模糊匹配改错地方 | 只做唯一精确匹配；多处匹配直接报错 |
| 失败留下半截文件 | 原子替换 + 失败清理用例 |
| 工具说明书变长抬高每轮固定成本 | 用 M0 抓包实测增量；描述写短、不重复系统提示里已有的内容 |
| 工具自己 resolve 与判定给的路径不一致 | 工具用判定返回的规范化路径；单独用例 |
| 与 `bash` 职责重叠 | 系统提示明确引导：改常规文件用结构化原语，跑命令用 `bash`（ADR-0016 已有此结论） |
