"""M3 阶段审查发现的漏洞的回归测试。

每一个都曾经是真实存在的漏洞，修复后加一条测试锁死。
最严重的两条直接违反 M3 的最高验收标准或能力边界文档：

1. **边界内 bash 也要审批** —— 违反"边界内零打扰"（人会被训练成闭眼点允许）；
2. **规则 prefix 按进程 cwd 解析** —— 规则会指向你没打算保护/放行的地方；
3. **审批提示说"不碰具体路径"** —— 但命令明明可能碰，人看不出自己在批准什么。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from meteor.cancel import CancelToken
from meteor.permission import AccessRequest, PermissionEngine, RuleError, RuleSet, load_rules
from meteor.permission.approval import ApprovalRequest, ApprovalResponse
from meteor.tools import ToolContext, ToolRegistry, execute_tool_call, make_bash_tool
from meteor.types import Boundary, SandboxMode, ToolCallBlock


class Approver:
    def __init__(self, approve: bool = True) -> None:
        self.approve = approve
        self.requests: list[ApprovalRequest] = []

    async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
        self.requests.append(request)
        return ApprovalResponse(self.approve, request.targets, "test")


def make_ctx(workspace: Path, *, mode: SandboxMode, approver: Any) -> ToolContext:
    return ToolContext(
        agent_id="root", workspace=workspace, cancel=CancelToken(),
        boundary=Boundary(workspace=workspace, mode=mode),
        engine=PermissionEngine(boundary=Boundary(workspace=workspace, mode=mode), rules=RuleSet()),
        approver=approver,
    )


class TestBoundaryInsideZeroAsk:
    """漏洞 1：边界内的 bash 命令曾被强制审批，违反"边界内零打扰"。"""

    async def test_plain_bash_in_workspace_needs_no_approval(self, tmp_path: Path) -> None:
        """默认档位下跑一条普通命令：**一次审批都不该有**。"""
        approver = Approver()
        result = await execute_tool_call(
            ToolCallBlock(id="c1", name="bash", arguments_raw='{"command": "echo hi"}'),
            ToolRegistry((make_bash_tool(),)),
            make_ctx(tmp_path, mode="workspace-write", approver=approver),
        )
        assert approver.requests == [], "边界内的命令不该问人——零打扰"
        assert result.is_error is False
        assert "hi" in result.content

    async def test_danger_full_access_bash_needs_no_approval(self, tmp_path: Path) -> None:
        approver = Approver()
        await execute_tool_call(
            ToolCallBlock(id="c1", name="bash", arguments_raw='{"command": "echo hi"}'),
            ToolRegistry((make_bash_tool(),)),
            make_ctx(tmp_path, mode="danger-full-access", approver=approver),
        )
        assert approver.requests == []

    async def test_read_only_bash_still_asks(self, tmp_path: Path) -> None:
        """D1：只读档位下每条命令 ask——这条不能被上面的修复误伤。"""
        approver = Approver()
        await execute_tool_call(
            ToolCallBlock(id="c1", name="bash", arguments_raw='{"command": "ls"}'),
            ToolRegistry((make_bash_tool(),)),
            make_ctx(tmp_path, mode="read-only", approver=approver),
        )
        assert len(approver.requests) == 1, "只读档位下每条命令都要人点头"
        assert approver.requests[0].command == "ls", "提示必须携带完整命令"

    async def test_outside_grant_still_asks(self, tmp_path: Path) -> None:
        """申请越界具体值时仍然要问——零打扰只针对边界内的操作。"""
        approver = Approver()
        await execute_tool_call(
            ToolCallBlock(id="c1", name="bash",
                          arguments_raw='{"command": "cat x", "grant_paths": ["/etc/hosts"]}'),
            ToolRegistry((make_bash_tool(),)),
            make_ctx(tmp_path, mode="workspace-write", approver=approver),
        )
        assert len(approver.requests) == 1
        assert "/etc/hosts" in approver.requests[0].targets[0]

    async def test_rule_deny_still_blocks_opaque_bash(self, tmp_path: Path) -> None:
        """规则 deny 对 opaque 工具同样生效——不能靠"无法解析"绕过。"""
        engine = PermissionEngine(
            boundary=Boundary(workspace=tmp_path),
            rules=load_rules(
                rules=[{"tool": "bash", "action": "exec", "prefix": "/etc", "verdict": "deny"}]
            ),
        )
        decision = engine.decide(
            AccessRequest("bash", "exec", paths=("/etc/hosts",), opaque=True)
        )
        assert decision.verdict == "deny"


class TestRulePrefixMustBeAbsolute:
    """漏洞 2：相对 prefix 会按进程 cwd 解析，规则指向不可控的位置。"""

    def test_relative_prefix_is_rejected(self) -> None:
        with pytest.raises(RuleError) as exc_info:
            load_rules(
                rules=[{"tool": "*", "action": "read", "prefix": "relative/dir",
                        "verdict": "deny"}]
            )
        assert "绝对路径" in str(exc_info.value)
        assert "当前目录" in str(exc_info.value)

    def test_absolute_prefix_is_accepted(self) -> None:
        rules = load_rules(
            rules=[{"tool": "*", "action": "read", "prefix": "/data", "verdict": "allow"}]
        )
        assert rules.rules[0].prefix == Path("/data")

    def test_tilde_prefix_is_accepted(self) -> None:
        """``~`` 展开后是绝对路径，应当接受。"""
        rules = load_rules(
            rules=[{"tool": "*", "action": "read", "prefix": "~/data", "verdict": "allow"}]
        )
        assert rules.rules[0].prefix.is_absolute()

    def test_prefix_does_not_depend_on_cwd(self, tmp_path: Path,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
        """绝对 prefix 无论 cwd 在哪都指向同一个地方。"""
        monkeypatch.chdir(tmp_path)
        rules = load_rules(
            rules=[{"tool": "*", "action": "read", "prefix": "/data", "verdict": "allow"}]
        )
        assert rules.rules[0].prefix == Path("/data")


class TestApprovalPromptHonesty:
    """漏洞 3：提示曾写"不碰具体路径"，但命令明明可能碰。"""

    async def test_command_without_targets_says_command_is_approved(self) -> None:
        from rich.console import Console

        from meteor.app.approver import TerminalApprover

        class S:
            async def prompt_async(self, _m: str, **_k: Any) -> str:
                return "n"

        console = Console(record=True, width=100, force_terminal=False)
        approver = TerminalApprover(console=console, session=S())
        await approver.ask(ApprovalRequest(
            tool_name="bash", action="exec", targets=(),
            reason="read-only 每条命令需确认",
            command="rm -rf ~/Documents", mode="read-only",
        ))
        text = console.export_text()
        assert "批准的是上面这条命令本身" in text
        assert "不碰具体路径或主机" not in text, "有命令时不能说它不碰路径"

    async def test_no_command_no_targets_says_nothing_touched(self) -> None:
        """真的既没有命令也没有具体值时，才说"不碰具体路径或主机"。"""
        from rich.console import Console

        from meteor.app.approver import TerminalApprover

        class S:
            async def prompt_async(self, _m: str, **_k: Any) -> str:
                return "n"

        console = Console(record=True, width=100, force_terminal=False)
        await TerminalApprover(console=console, session=S()).ask(ApprovalRequest(
            tool_name="calc", action="read", targets=(), reason="r",
        ))
        assert "不碰具体路径或主机" in console.export_text()
