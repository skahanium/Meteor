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

M7（多智能体完整）的施工计划与分步施工单，每篇开头都写明生命周期：

- [m7-plan.md](m7-plan.md) —— M7 总计划：目标与最高验收标准、开工前现状（已逐项核对代码）、
  明确不做什么、开工前要拍板的决定（17 条）、分步施工单与体量配平规则、施工中已知的坑、结项三问；
- `m7/` —— 17 份分步施工单（`step-00` … `step-16`）与
  [experiment-design.md](m7/experiment-design.md)（委派 vs 直做的成本实验设计）。
  四条线：**树与委派**（step-02…06、09）· **写隔离**（step-07…08）·
  **TUI 前端**（step-10…12）· **L2 与第 3 级接口**（step-13…14），收尾在 step-16；
  step-01 是探路步（git worktree 与 Textual 事件泵），不写进 `src/`。

M7 的长期文档草稿已按惯例写在 `docs/` 下（[原理 09](../docs/10-concepts/09-multi-agent.md)、
[ADR-0023](../docs/20-design/decisions/0023-agent-tree-and-delegation.md) /
[0024](../docs/20-design/decisions/0024-write-isolation.md) /
[0025](../docs/20-design/decisions/0025-tui-frontend.md) /
[0026](../docs/20-design/decisions/0026-self-built-tools-l2.md)），
阶段结束时定稿，不随 `notes/` 一起删。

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
