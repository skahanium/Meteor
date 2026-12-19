# 04 · 权限与沙箱

> 状态：待写（M3 阶段实现前补齐）

## 这一篇会讲什么

- **三层防线各防什么**：策略（进程内规则）、沙箱（操作系统级限制）、可逆性（快照/undo）。
  用一张表说清每层防得住什么、防不住什么。
- **策略为什么拦不住有意绕过**：字符串匹配拦不住 `base64 ~/.ssh/id_rsa`。
- **沙箱为什么是"边界内完全信任"的前提**：没有它，边界只是减速带。
- **按平台的做法**：macOS Seatbelt、Linux Landlock / bubblewrap、Windows 受限令牌 + ACL。
- **失败即关闭**：审批系统连不上时，拒绝执行而不是默认放行。
- **提示注入**：不可信内容里藏着指令，模型分不清数据和指令。

## 相关

- 已写：[能力边界](../20-design/boundary.md)、[ADR-0006](../20-design/decisions/0006-trust-boundary.md)、[ADR-0007](../20-design/decisions/0007-sandbox-stages.md)
