# M4-2 · 确定性标记器：识别四类死内容

> 生命周期：M4 阶段结束时删除。结论回写 `docs/20-design/decisions/0014-context-edit-scheduling.md`。

> **状态：已完成**（2026-12-22）。落地：`context/marks.py`（四类规则 + 优先级 + 幂等）。
> 新增 30 个测试，共 899 passed。

## 一、目标

实现 ADR-0014 决定 1 的第一层：**零成本、零额外模型调用的确定性规则标记**。
它依托 M3 的结构化原语——`read_file` / `write_file` / `edit_file` 的
`metadata["path"]` 是精确的 `Path`，不是猜出来的。

## 二、依赖

M4-1（标记事件）。**不依赖**清扫——标记只写事件，不改投影。

## 三、交付物

新建 `src/meteor/context/marks.py`：

- `find_superseded(events)`：同一路径被 `read_file` **重新读取** → 旧读标 `superseded`；
- `find_stale(events)`：文件被 `edit_file` / `write_file` 改过 → 该文件的旧读标 `stale`；
- `find_duplicate(events)`：工具输出的**规范化签名**完全重复 → 旧条标 `duplicate`；
- `find_similar(events)`：前 N 个字符相同的工具输出 → 旧条标 `similar`
  （ADR-0014 明说"只能用简单启发式，不能太复杂"）；
- `mark_context(log, agent_id) -> tuple[ContextMarkedEvent, ...]`：
  从日志算出全部标记并**追加**（幂等：已标记过的目标不重复标）。

**签名怎么算**：规范化 = 去掉首尾空白、折叠连续空白、去掉时间戳与路径前缀等易变部分。
**不要**用哈希——哈希看不出"相似"，而 `similar` 这类需要前缀比较。

## 四、验收标准

- 四类标记各有用例，且**只标记旧的那条**（新读不标）；
- **标记不改写历史**：标记前后 `log.all_events()` 的原有部分逐字不变；
- **幂等**：跑两次 `mark_context()` 不产生重复标记事件；
- **跨平台路径比较**：`paths` 用 `Path` 比较，Windows 大小写不敏感由 `normalize` 处理；
- **`bash` 绕道读文件不假装能追踪**：`read_file` 的路径 100% 精确；
  `bash` 造成的重复只按输出签名判（ADR-0016 的诚实界定）；
- **无 I/O**：标记器只读日志，不碰文件系统（跑测试时目录可能已被删）；
- 架构守卫：`context/marks.py` **不得导入 `tools/`**——它通过事件里的 `metadata` 拿路径，
  不直接依赖工具实现。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 误标导致模型需要的信息被清掉 | 标记只标"旧的/重复的"，**不标唯一的**；`similar` 阈值保守（前 200 字符） |
| 签名把不同内容判成重复 | 规范化只去易变部分（空白、时间戳），不改实质内容；反例用例 |
| 标记器自己出 bug 污染日志 | 幂等 + 只追加；测试断言标记前后历史不变 |
| `bash` 输出无法可靠判路径 | 诚实：只按输出签名判重复，不假装能追踪路径 |
