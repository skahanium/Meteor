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

（空——M2 已结项，其施工计划与调研笔记的结论已全部回写进 `docs/`：

- M2 施工计划的结论 → [原理 04](../docs/10-concepts/04-session-log.md)、
  [ADR-0008](../docs/20-design/decisions/0008-log-is-source-of-truth.md)、
  [ADR-0017](../docs/20-design/decisions/0017-session-storage-and-fork.md)、
  [调试指南](../docs/30-guide/debugging.md)；
- 调研笔记的结论 → ADR-0004 / 0006 / 0014 与 [能力边界](../docs/20-design/boundary.md)。）

## M4 施工计划（进行中）

- [`m4-plan.md`](m4-plan.md) —— M4 总计划：目标、明确不做、待拍板决定、分步表、已知的坑；
- [`m4/`](m4/) —— M4-1 ~ M4-8 八份分步施工单。
  生命周期：M4 阶段结束时删除，结论回写 `docs/`（**ADR-0014 定稿**、原理 02、调试指南）。

## 已结项

M3 的结论已全部回写进 `docs/`（[原理 05](../docs/10-concepts/05-permissions.md)、
[ADR-0018](../docs/20-design/decisions/0018-permission-and-approval.md)、
[能力边界](../docs/20-design/boundary.md)、
[事件类型字典](../docs/40-reference/events.md)、
[调试指南](../docs/30-guide/debugging.md) 的"查权限问题"一节），短期文档已删除。
