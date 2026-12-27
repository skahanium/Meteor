# M7-14 · 拦截第 3 级接口

> 生命周期：M7 阶段结束时删除。结论回写 `docs/20-design/decisions/0007-sandbox-stages.md`（修订：第 3 级接口定形）、`docs/20-design/boundary.md`（三级现状）、`docs/20-design/overview.md`（`sandbox/` 模块表）、`docs/30-guide/debugging.md`。

> **状态：**（开工时回填）

## 一、目标

ADR-0007 的第 3 级是"**留出隔离环境的接口**"，愿景明确"容器 / 微虚拟机隔离：
留接口，不自己实现（成本是另一个量级）"。

本步**只做接口**：`SandboxLevel` 加 `3`、第三层 provider 协议、探测与降级语义、
横幅如实报告级别——**不实现容器 / 微虚拟机**。

现状核对：`sandbox/base.py:26-28` 的 `SandboxLevel = Literal[1, 2]` 类型上没有第 3 级；
`resolve_sandbox` 只认 Seatbelt / Null；横幅只有三种文案；
`app/permissions.py:117` 的 `readonly_enforced` 硬编码 `== 2`。

## 二、依赖

M7-0。**与树线、写隔离线、TUI 线都无依赖**，可全程并行。

## 三、交付物

- `SandboxLevel` 加 `3`；
- `src/meteor/sandbox/isolation.py`（新建）：第三层 provider 协议（`level == 3`）+
  能力探测（**永不抛异常**）+ 降级语义（3 → 2 → 1，**如实报告当前级别与原因**）；
- 横幅第 3 级文案（"第 3 级未实装"必须说清楚，不能让人以为有隔离环境）；
- 降级事件语义扩展（现在只在 `level == 1` 时记 `SandboxDegradedEvent`）；
- `readonly_enforced` 从 `== 2` 改成"≥ 2"；
- 测试：`tests/test_m7_isolation_level3.py`。

## 四、验收标准

- 第 3 级**未实装时如实报告**（横幅 + 事件 + 探测原因），不谎称有隔离环境；
- 降级链 3 → 2 → 1 每一级都有用例，且**降级绝不放宽判定**；
- 探测自己坏了也不能掀翻启动（照 M6-2 的纪律）；
- 判定器在第 3 级可用时的行为与第 2 级一致（`readonly_enforced` 的 `>= 2`）；
- 既有 M6 沙箱用例零回归（`test_m6_sandbox_*.py` 全部仍过）；
- 2109 零回归；`basedpyright` 0/0。

- **通用六项全绿**：真实 `run_agent` 端到端、恢复 / 分叉回归、`basedpyright` 0 error / 0 warning、
  `loop.py` ≤ 300（且 `< 291`）、架构守卫全过（条数同步 `development.md`，有元测试守）、2109 基线零回归。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 只有接口没有实现 | 原则 9：必须能说出这一层换来了什么（换来"隔离环境可插"）；没有实现就**不许**在横幅里暗示它生效 |
| 与 M6 降级矩阵的交互 | 降级矩阵的六行语义不变；第 3 级只是多一层可报告的级别 |
| 硬编码 `== 2` 漏改 | 有一条用例专门断言 `readonly_enforced` 在第 3 级也为真 |
| 范围蔓延到容器实现 | 本步**不做**任何容器 / 微虚拟机；远程或容器实现是后续阶段 |
