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

暂无。下一阶段（M6）开工前，在这里写它的施工计划与分步施工单，并在每篇开头写明生命周期。

## 已结项

M2、M3、M4、M5 的短期文档均已删除，结论见 `docs/` 与 git 历史：

- M4 → [原理 02](../docs/10-concepts/02-context-assembly.md)、
  [ADR-0014](../docs/20-design/decisions/0014-context-edit-scheduling.md)、
  [路线图](../docs/90-roadmap.md)；
- M5 → [原理 06](../docs/10-concepts/06-reliability.md)、
  [ADR-0019](../docs/20-design/decisions/0019-retry-fallback-budget.md) /
  [ADR-0020](../docs/20-design/decisions/0020-snapshot-and-undo.md)（已定稿）、
  [ADR-0018](../docs/20-design/decisions/0018-permission-and-approval.md)（修订留痕）、
  [路线图的 M5 一节](../docs/90-roadmap.md)（交付、复盘修复表、局限与验证记录）。
