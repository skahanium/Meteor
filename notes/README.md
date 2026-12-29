# 短期文档区

这里放**阶段性、临时性**的文档：施工计划、调研笔记、实验记录、待定问题的草稿。

## 规则

1. **每篇开头必须写生命周期**，例如：
   `> 生命周期：M3 阶段结束时删除`
2. **过时即删**，不归档、不留档。阶段结束时的清理清单里要包含它。
3. **结论要回写**。短期文档里得出的、长期成立的结论，必须写进 `docs/` 下对应的长期文档；
   回写完成后，短期文档就可以删了。
4. **不要在这里写"以后会用到"的东西**。判断标准见 [docs/README.md](../docs/README.md) 的长期文档判据。

## 长期文档与短期文档的界限

> 一篇文档算长期，当且仅当：**当前阶段结束后它仍然成立，而且一个后来加入的人需要它才能理解代码。**

`docs/` 只放长期文档；其余都在这里。

## 当前内容

（空）——M7 已结项，短期文档（`m7-plan.md` 与整个 `m7/`）已按规则删除，结论去向见下面「已结项」。

## 已结项

M2、M3、M4、M5、M6 的短期文档均已删除，结论见 `docs/` 与 git 历史：

- M4 → [原理 02](../docs/10-concepts/02-context-assembly.md)、
  [ADR-0014](../docs/20-design/decisions/0014-context-edit-scheduling.md)、
  [路线图](../docs/90-roadmap.md)；
- M5 → [原理 06](../docs/10-concepts/06-reliability.md)、
  [ADR-0019](../docs/20-design/decisions/0019-retry-fallback-budget.md) /
  [ADR-0020](../docs/20-design/decisions/0020-snapshot-and-undo.md)（已定稿）、
  [ADR-0018](../docs/20-design/decisions/0018-permission-and-approval.md)（修订留痕）、
  [路线图的 M5 一节](../docs/90-roadmap.md)（交付、复盘修复表、局限与验证记录）；
- M6 → [原理 07 · 扩展点](../docs/10-concepts/07-extension-points.md) /
  [原理 08 · 操作系统沙箱](../docs/10-concepts/08-os-sandbox.md)（已定稿）、
  [ADR-0021](../docs/20-design/decisions/0021-extension-points.md) /
  [ADR-0022](../docs/20-design/decisions/0022-sandbox-level-2.md)（已定稿）、
  [ADR-0006](../docs/20-design/decisions/0006-trust-boundary.md) /
  [ADR-0007](../docs/20-design/decisions/0007-sandbox-stages.md) /
  [ADR-0018](../docs/20-design/decisions/0018-permission-and-approval.md)（修订留痕）、
  [配置项参考](../docs/40-reference/config.md)（新增）、
  [路线图的 M6 一节](../docs/90-roadmap.md)（交付、复盘修复表、局限与验证记录）。
  M6-1 的探路脚本（`spike_seatbelt.py`，14 条用例）与逃逸面清单（`escape-surface.md`）
  随阶段删除——它们的结论在原理 08 第二节与 ADR-0022，**证据现由
  `tests/test_m6_sandbox_escape.py` 的 32 格逃逸矩阵维持**。
- M7 → [原理 09 · 多智能体](../docs/10-concepts/09-multi-agent.md)（已定稿）、
  [ADR-0023](../docs/20-design/decisions/0023-agent-tree-and-delegation.md) /
  [ADR-0024](../docs/20-design/decisions/0024-write-isolation.md) /
  [ADR-0025](../docs/20-design/decisions/0025-tui-frontend.md) /
  [ADR-0026](../docs/20-design/decisions/0026-self-built-tools-l2.md)（均已定稿）、
  [ADR-0004](../docs/20-design/decisions/0004-multi-agent-first-class.md) /
  [ADR-0005](../docs/20-design/decisions/0005-self-built-tools.md) /
  [ADR-0007](../docs/20-design/decisions/0007-sandbox-stages.md) /
  [ADR-0011](../docs/20-design/decisions/0011-frontend-architecture.md) /
  [ADR-0016](../docs/20-design/decisions/0016-core-tool-surface.md) /
  [ADR-0018](../docs/20-design/decisions/0018-permission-and-approval.md)（修订留痕）、
  [事件字典](../docs/40-reference/events.md)（补 `worktree`）、
  [配置项参考](../docs/40-reference/config.md)（写明 M7 没有新增键）、
  [调试指南](../docs/30-guide/debugging.md)（委派 / L2 / TUI 三节）、
  [测试指南](../docs/30-guide/testing.md)（四张矩阵 + 复跑委派成本实验）、
  [设计总览](../docs/20-design/overview.md) / [解耦地图](../docs/20-design/decoupling.md) /
  [术语表](../docs/00-why/glossary.md)、
  [路线图的 M7 一节](../docs/90-roadmap.md)（交付、复盘修复表、局限与验证记录）。
  M7-1 的探路脚本与记录（`spike_tui.py` / `spike_worktree.py` / `spike-surface.md`）随阶段删除——
  它们的结论在 ADR-0024 / ADR-0025 正文，**证据现由两档写隔离的真实 git 用例、
  `tests/test_m7_tui_skeleton.py`（事件泵 / 队列式审批 / 跨线程 emit / 退出 `deny_all`）与
  `tests/test_m7_tui_panels.py`（四件套与共享审批锁）维持，真实伪终端冒烟另见
  `tests/test_m7_tui_pty.py`（`METEOR_PTY_SMOKE=1`）**；M7-15 的实验设计（`experiment-design.md`）
  也随阶段删除——设计与结论在 ADR-0023 的「实验回答了什么」，**可复跑脚本是
  `src/meteor/testing/delegation_experiment.py`**。
