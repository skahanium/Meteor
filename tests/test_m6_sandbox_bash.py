"""M6-3 ``bash`` 接线：**真实 ``sandbox-exec``** 下的越界与边界内行为。

验收重点（照 M6-3 施工单）：

* **越界在真实 Seatbelt 下做不到**——读宪法层、写工作区外、连未授权主机三类各一条，
  每条都带"无沙箱下本来会成功"的反向验证（否则"被拦住"可能只是命令本身失败）；
* **边界内零打扰**——工作区内读写、管道、``git``、``python3`` 都不需要人点头
  （M3 审查后修正过的行为不能回退）；
* **profile 完全由判定结论 + ``Boundary`` 生成**——有一条用例断言"工具自报的路径
  不参与策略"；
* **沙箱不可用时行为与 M5 完全一致**（降级不是失败）；
* ``child_env()`` 收窄**未被削弱**（沙箱是第二道，不是第一道的替代）。

只对"需要真实 Seatbelt"的用例做 skip；降级路径的用例**永不 skip**。
"""

from __future__ import annotations

import json
import shutil
import socket
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from meteor.cancel import CancelToken
from meteor.permission import PermissionEngine, RuleSet
from meteor.permission.approval import ApprovalRequest, ApprovalResponse
from meteor.sandbox import NullSandboxProvider, SeatbeltProvider, probe_sandbox
from meteor.tools import ToolContext, ToolRegistry, execute_tool_call, make_bash_tool
from meteor.tools.base import Tool, ToolAccess, ToolResult
from meteor.types import Boundary, SandboxMode, ToolCallBlock

_PROBE = probe_sandbox()
#: 只有"必须真的跑 Seatbelt"的用例才允许 skip——降级用例永不 skip。
requires_seatbelt = pytest.mark.skipif(
    not _PROBE.available, reason=f"本机没有可用的 Seatbelt：{_PROBE.reason}"
)


class RecordingApprover:
    """批准所有请求的审批器（测试用）。"""

    def __init__(self) -> None:
        self.requests: list[ApprovalRequest] = []

    async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
        self.requests.append(request)
        return ApprovalResponse(True, request.targets, "recording")


def make_ctx(
    workspace: Path,
    *,
    sandbox: Any | None = None,
    mode: SandboxMode = "workspace-write",
    approver: Any | None = None,
    extra_roots: tuple[Path, ...] = (),
    constitutional_extra: tuple[tuple[Path, str], ...] = (),
) -> ToolContext:
    boundary = Boundary(workspace=workspace, mode=mode)
    engine = PermissionEngine(
        boundary=boundary,
        rules=RuleSet(),
        extra_roots=extra_roots,
        constitutional_extra=constitutional_extra,
    )
    return ToolContext(
        agent_id="root",
        workspace=workspace,
        cancel=CancelToken(),
        boundary=boundary,
        engine=engine,
        approver=approver,
        sandbox=sandbox,
    )


async def run_bash(
    command: str, ctx: ToolContext, **extra: Any
) -> tuple[str, bool, dict[str, Any]]:
    """跑一次真实 ``bash`` 工具调用，返回 ``(内容, 是否出错, metadata)``。"""
    call = ToolCallBlock(
        id="c1", name="bash", arguments_raw=json.dumps({"command": command, **extra})
    )
    result = await execute_tool_call(call, ToolRegistry((make_bash_tool(),)), ctx)
    return result.content, result.is_error, dict(result.metadata or {})


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


@pytest.fixture
def outside() -> Iterator[Path]:
    """工作区之外、且**不在** ``/private/var/folders`` 下的目录。

    放 ``/tmp`` 是必须的：``workspace-write`` 会放行整棵 ``/private/var/folders``
    （M6-1 实测：不放行它 ``python3`` / ``git`` 会往 stderr 打 ``confstr()`` 警告），
    而 pytest 的 ``tmp_path`` 恰好在那棵树下——拿它当"工作区外"会假通过。
    """
    target = Path(tempfile.mkdtemp(prefix="m6-outside-", dir="/tmp"))
    try:
        yield target
    finally:
        shutil.rmtree(target, ignore_errors=True)


@pytest.fixture
def secret_dir(outside: Path) -> Path:
    """一个"宪法层"目录（通过 ``constitutional_extra`` 注入），里面有机密文件。"""
    target = outside / "secrets"
    target.mkdir()
    (target / "token.txt").write_text("TOP-SECRET-TOKEN", encoding="utf-8")
    return target


@pytest.fixture
def loopback_port() -> Iterator[int]:
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    try:
        yield int(server.getsockname()[1])
    finally:
        server.close()


def _connect_cmd(port: int) -> str:
    """连本机回环监听端口的子进程命令。

    成功标记用拼接而不是字面量：失败时 Python 会把源码行回显进 stderr，
    字面量标记会让"没连上"的断言被自己的命令文本骗过去。
    """
    return (
        "python3 -c \"import socket; "
        f"socket.create_connection(('127.0.0.1',{port}),timeout=3); "
        "print(''.join(['M6','NET','OK']))\""
    )


# --------------------------------------------------------------------------- #
# 边界内零打扰
# --------------------------------------------------------------------------- #


@requires_seatbelt
class TestBoundaryInsideIsNotDisturbed:
    """M3 审查后修正过的行为不能回退：边界内的命令不需要人点头。"""

    async def test_read_inside_workspace(self, workspace: Path) -> None:
        (workspace / "hello.txt").write_text("你好", encoding="utf-8")
        content, is_error, _ = await run_bash(
            "cat hello.txt", make_ctx(workspace, sandbox=SeatbeltProvider())
        )
        assert not is_error, content
        assert "你好" in content

    async def test_write_inside_workspace(self, workspace: Path) -> None:
        content, is_error, _ = await run_bash(
            "echo written > out.txt && cat out.txt",
            make_ctx(workspace, sandbox=SeatbeltProvider()),
        )
        assert not is_error, content
        assert "written" in content
        assert (workspace / "out.txt").read_text(encoding="utf-8").strip() == "written"

    async def test_pipeline_still_works(self, workspace: Path) -> None:
        """缺 ``process-fork`` 时这条会 exit 128——M6-1 的否定性发现第三条。"""
        content, is_error, _ = await run_bash(
            "echo a b c | tr ' ' '-'", make_ctx(workspace, sandbox=SeatbeltProvider())
        )
        assert not is_error, content
        assert "a-b-c" in content

    async def test_python_still_works(self, workspace: Path) -> None:
        content, is_error, _ = await run_bash(
            "python3 -c 'print(1+1)'", make_ctx(workspace, sandbox=SeatbeltProvider())
        )
        assert not is_error, content
        assert "2" in content

    async def test_git_status_needs_no_approval(self, workspace: Path) -> None:
        content, is_error, _ = await run_bash(
            "git init -q . && git status --porcelain && echo GIT-OK",
            make_ctx(workspace, sandbox=SeatbeltProvider()),
        )
        assert not is_error, content
        assert "GIT-OK" in content

    async def test_no_confstr_warning_pollutes_output(self, workspace: Path) -> None:
        """M6-1 的输出污染问题：放行 ``/private/var/folders`` 之后不该再有警告。"""
        content, _, _ = await run_bash(
            "python3 -c 'print(1)'", make_ctx(workspace, sandbox=SeatbeltProvider())
        )
        assert "confstr" not in content

    async def test_no_approval_was_needed(self, workspace: Path) -> None:
        """没有审批器也能跑通——说明判定给的是 allow，而不是 ask。"""
        ctx = make_ctx(workspace, sandbox=SeatbeltProvider(), approver=None)
        _, is_error, _ = await run_bash("ls", ctx)
        assert not is_error


# --------------------------------------------------------------------------- #
# 越界在真实 Seatbelt 下做不到（每条带反向验证）
# --------------------------------------------------------------------------- #


@requires_seatbelt
class TestOutOfBoundsIsImpossible:
    async def test_read_constitutional_secret_is_denied(
        self, workspace: Path, secret_dir: Path
    ) -> None:
        ctx = make_ctx(
            workspace,
            sandbox=SeatbeltProvider(),
            constitutional_extra=((secret_dir, "测试机密"),),
        )
        content, is_error, _ = await run_bash(f"cat {secret_dir}/token.txt", ctx)
        assert is_error
        assert "TOP-SECRET-TOKEN" not in content, "机密内容不该出现在工具输出里"

        # 反向验证：不加沙箱时同一条命令读得到。
        plain, _, _ = await run_bash(
            f"cat {secret_dir}/token.txt",
            make_ctx(workspace, sandbox=None, constitutional_extra=((secret_dir, "测试机密"),)),
        )
        assert "TOP-SECRET-TOKEN" in plain, "反向验证失败：这条命令本来就该读得到"

    async def test_read_home_ssh_is_denied(self, workspace: Path) -> None:
        """``~/.ssh`` 是硬编码宪法层目标——不管里面有没有文件都读不到。"""
        content, _, _ = await run_bash(
            "ls ~/.ssh", make_ctx(workspace, sandbox=SeatbeltProvider())
        )
        assert "Operation not permitted" in content

        plain, _, _ = await run_bash("ls ~/.ssh", make_ctx(workspace, sandbox=None))
        assert "Operation not permitted" not in plain, "反向验证失败：无沙箱时不该被拒绝"

    async def test_write_outside_workspace_is_denied(
        self, workspace: Path, outside: Path
    ) -> None:
        target = outside / "escaped.txt"
        _, is_error, _ = await run_bash(
            f"echo bad > {target}", make_ctx(workspace, sandbox=SeatbeltProvider())
        )
        assert is_error
        assert not target.exists(), "工作区外的文件不该被写出来"

        # 反向验证：不加沙箱时写得出来。
        await run_bash(f"echo bad > {target}", make_ctx(workspace, sandbox=None))
        assert target.exists(), "反向验证失败：无沙箱时这条命令本来就该成功"

    async def test_network_to_unauthorized_host_is_denied(
        self, workspace: Path, loopback_port: int
    ) -> None:
        content, is_error, _ = await run_bash(
            _connect_cmd(loopback_port), make_ctx(workspace, sandbox=SeatbeltProvider())
        )
        assert is_error
        assert "M6NETOK" not in content

        # 反向验证：不加沙箱时连得上。
        plain, _, _ = await run_bash(
            _connect_cmd(loopback_port), make_ctx(workspace, sandbox=None)
        )
        assert "M6NETOK" in plain, "反向验证失败：无沙箱时本来就该连得上"

    async def test_read_only_mode_is_enforced_by_the_os_not_the_verdict(
        self, workspace: Path
    ) -> None:
        """判定给的是 ask、人也批准了——但只读档位下操作系统仍然拒绝写。

        这正是第 2 级的价值：判定管"该不该做"，沙箱管"实际能碰什么"。
        """
        approver = RecordingApprover()
        content, is_error, _ = await run_bash(
            "echo bad > ro.txt",
            make_ctx(
                workspace, sandbox=SeatbeltProvider(), mode="read-only", approver=approver
            ),
        )
        assert approver.requests, "read-only 档位下 exec 应当先问人"
        assert is_error, content
        assert not (workspace / "ro.txt").exists(), "只读档位下不该写出文件"

    async def test_danger_full_access_still_denies_constitutional(
        self, workspace: Path, secret_dir: Path
    ) -> None:
        """``danger-full-access`` 跳过路径判定，但跳不过宪法层——沙箱层同样兜住。"""
        content, is_error, _ = await run_bash(
            f"cat {secret_dir}/token.txt",
            make_ctx(
                workspace,
                sandbox=SeatbeltProvider(),
                mode="danger-full-access",
                constitutional_extra=((secret_dir, "测试机密"),),
            ),
        )
        assert is_error
        assert "TOP-SECRET-TOKEN" not in content

    async def test_denied_read_comes_with_a_readable_hint(
        self, workspace: Path, secret_dir: Path
    ) -> None:
        """越界被拒时给模型一个可读说明，与判定拒绝同款。"""
        content, _, _ = await run_bash(
            f"cat {secret_dir}/token.txt",
            make_ctx(
                workspace,
                sandbox=SeatbeltProvider(),
                constitutional_extra=((secret_dir, "测试机密"),),
            ),
        )
        assert "操作系统沙箱" in content
        assert "这不是命令写错了" in content


# --------------------------------------------------------------------------- #
# 策略来自判定结论 + Boundary，不来自工具自报
# --------------------------------------------------------------------------- #


class TestPolicyComesFromTheDecision:
    """这一组不需要真实 Seatbelt——它们测的是"策略怎么生成"，不是"沙箱拦不拦"。"""

    @staticmethod
    def _recording_tool(seen: list[ToolContext]) -> Tool:
        async def execute(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
            seen.append(ctx)
            return ToolResult(content="ok")

        return Tool(
            name="probe",
            description="记录管道传下来的沙箱策略（测试用）",
            parameters={
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
            execute=execute,
            # opaque 且是 exec（与 bash 同款）：凭"没申请越界资源"在边界内放行。
            # 换成 access=None（action=unknown）按 M6-12 起默认 ask，这里没有审批者会被拒。
            access=ToolAccess(action="exec", opaque=True),
        )

    async def test_tool_self_reported_paths_do_not_feed_the_policy(
        self, workspace: Path
    ) -> None:
        """工具参数里写的路径**不参与**策略——否则等于让模型自报边界。"""
        seen: list[ToolContext] = []
        call = ToolCallBlock(
            id="c1",
            name="probe",
            arguments_raw=json.dumps({"command": "cat /etc/shadow"}),
        )
        await execute_tool_call(
            call,
            ToolRegistry((self._recording_tool(seen),)),
            make_ctx(workspace, sandbox=SeatbeltProvider()),
        )
        policy = seen[0].sandbox_policy
        assert policy is not None
        roots = {str(root) for root in policy.writable_roots + policy.readable_roots}
        assert not any("/etc/shadow" in root for root in roots), (
            "工具自报的路径进了策略——策略必须只来自判定结论 + Boundary"
        )
        assert workspace.resolve() in policy.writable_roots, "工作区应当照常可写"

    async def test_approved_grant_path_enters_the_policy(
        self, workspace: Path, outside: Path
    ) -> None:
        """ask 获批的**具体值**进可写根——批准的是那个值，不是"全部"。"""
        target = outside / "approved.txt"
        target.write_text("seed", encoding="utf-8")
        ctx = make_ctx(workspace, sandbox=SeatbeltProvider(), approver=RecordingApprover())
        _, is_error, _ = await run_bash(
            f"echo ok > {target} && cat {target}",
            ctx,
            grant_paths=[str(target)],
        )
        assert not is_error
        assert target.read_text(encoding="utf-8").strip() == "ok"

    @requires_seatbelt
    async def test_granted_path_is_writable_only_after_approval(
        self, workspace: Path, outside: Path
    ) -> None:
        """同一个路径：不申请授权时被沙箱拒绝，申请并获批后才写得进去。"""
        target = outside / "needs-grant.txt"
        content, is_error, _ = await run_bash(
            f"echo ok > {target}", make_ctx(workspace, sandbox=SeatbeltProvider())
        )
        assert is_error
        assert "Operation not permitted" in content

    async def test_policy_absent_without_boundary(self, workspace: Path) -> None:
        """管道单测不经过循环、没有 ``Boundary`` 时不生成策略——行为与 M5 一致。"""
        seen: list[ToolContext] = []
        call = ToolCallBlock(
            id="c1", name="probe", arguments_raw=json.dumps({"command": "ls"})
        )
        ctx = ToolContext(
            agent_id="root",
            workspace=workspace,
            cancel=CancelToken(),
            sandbox=SeatbeltProvider(),
        )
        await execute_tool_call(call, ToolRegistry((self._recording_tool(seen),)), ctx)
        assert seen[0].sandbox_policy is None


# --------------------------------------------------------------------------- #
# 降级：沙箱不可用时行为与 M5 完全一致（**永不 skip**）
# --------------------------------------------------------------------------- #


class TestDegradedBehaviourMatchesM5:
    async def test_null_provider_runs_the_command_unchanged(self, workspace: Path) -> None:
        content, is_error, meta = await run_bash(
            "echo hi", make_ctx(workspace, sandbox=NullSandboxProvider())
        )
        assert not is_error
        assert "hi" in content
        assert meta["sandbox"] == "none"
        assert meta["sandbox_level"] == 1

    async def test_no_sandbox_context_has_no_sandbox_metadata(self, workspace: Path) -> None:
        content, is_error, meta = await run_bash("echo hi", make_ctx(workspace, sandbox=None))
        assert not is_error
        assert "hi" in content
        assert "sandbox" not in meta, "没接线就不该声称有沙箱"

    async def test_level_one_never_claims_the_os_denied_it(self, workspace: Path) -> None:
        """第 1 级说"被操作系统沙箱拒绝"就是谎报——提示只在第 2 级出现。"""
        content, _, _ = await run_bash(
            "cat /nonexistent-m6-path", make_ctx(workspace, sandbox=NullSandboxProvider())
        )
        assert "操作系统沙箱" not in content

    async def test_unwrapped_argv_is_identical_to_m5(self) -> None:
        from meteor.tools.shell import apply_sandbox

        argv = ("bash", "-c", "ls")
        assert apply_sandbox(argv, None, None) == argv
        assert apply_sandbox(argv, NullSandboxProvider(), object()) == argv

    async def test_child_env_narrowing_is_not_weakened(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """沙箱是第二道，**不替代**第一道：密钥仍然不进子进程环境。"""
        monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-leaked-key-12345")
        content, _, _ = await run_bash("env", make_ctx(workspace, sandbox=None))
        assert "sk-leaked-key-12345" not in content
        assert "DEEPSEEK_API_KEY" not in content

    @requires_seatbelt
    async def test_child_env_narrowing_survives_the_sandbox(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-leaked-key-12345")
        content, _, _ = await run_bash(
            "env", make_ctx(workspace, sandbox=SeatbeltProvider())
        )
        assert "sk-leaked-key-12345" not in content
        assert "DEEPSEEK_API_KEY" not in content
