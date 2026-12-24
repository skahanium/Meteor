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

（空——M4 已结项，其施工计划、调研笔记与实验记录的结论已全部回写进 `docs/`：

- M4 的压缩机制与实测 → [原理 02](../docs/10-concepts/02-context-assembly.md)、
  [原理 03](../docs/10-concepts/03-tools.md)、
  [ADR-0014](../docs/20-design/decisions/0014-context-edit-scheduling.md)（**已定稿**）、
  [事件类型字典](../docs/40-reference/events.md)、
  [调试指南](../docs/30-guide/debugging.md)、
  [术语表](../docs/00-why/glossary.md)、
  [路线图](../docs/90-roadmap.md)；
- 2×2 实验的脚本留在代码里（`src/meteor/testing/compaction_experiment.py`，
  可复跑：`pdm run python -m meteor.testing.compaction_experiment --all`）——
  结论已写进 ADR-0014，脚本留着是因为"推翻条件"里第一条就是"拿到真实后端要重跑"；
- M2 / M3 的结论回写位置见 git 历史。）

## 已结项

M2、M3、M4 的短期文档均已删除，结论见上。
