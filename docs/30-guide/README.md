# 指南区

> 状态：索引

这一区是"怎么做"的说明：怎么装、怎么跑、怎么改。

| 文档 | 内容 |
|---|---|
| [development.md](development.md) | 环境准备、常用命令、项目结构、工具链 |
| [testing.md](testing.md) | 假模型、抓包、X 光片怎么用；测试的三个层次 |
| [debugging.md](debugging.md) | 用 `--json` 事件流和 X 光片定位 agent 问题 |
| [check_svg.py](check_svg.py) | 校验架构图（SVG）的脚本：文字越界 / 重叠 / 压边框、连接线箭头悬空 |

改过 `docs/20-design/*.svg` 之后，在仓库根目录跑一遍：

```bash
pdm run python docs/30-guide/check_svg.py
```

遇到运行期问题优先查 [调试指南](debugging.md)。
