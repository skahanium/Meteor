"""M6-5 授权联动与 read-only 语义变更。

验收重点（照 M6-5 施工单）：

* 获批的具体值在本次子进程里放行，**下一次调用不继承**（有专门用例）；
* 越界被拒后模型拿到的说明**写明可以申请授权**——只读档位除外，
  那里申请了也没用，提示必须如实说（否则模型白跑一轮审批）；
* ``read-only`` + 沙箱可用：``bash`` 零打扰，且写操作**真的被操作系统拒绝**；
* ``read-only`` + 降级：**仍然是 ask**——降级不能放宽判定（本步最容易做错的一格）；
* 批准的是**具体值**不是规则：批一个文件不等于批它所在的目录；
* 恢复 / 分叉后档位与沙箱能力保持一致（M4 教训）。

需要真实 Seatbelt 的用例可以 skip；降级路径与纯判定用例**永不 skip**。
"""

from __future__ import annotations

import io
import json
import shutil
import socket
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from meteor.app.cli import async_main
from meteor.cancel import CancelToken
from meteor.permission import AccessRequest, PermissionEngine, RuleSet
from meteor.permission.approval import ApprovalRequest, ApprovalResponse
from meteor.sandbox import NullSandboxProvider, SeatbeltProvider, probe_sandbox
from meteor.testing.fake_model import FakeModel
from meteor.tools import ToolContext, ToolRegistry, execute_tool_call, make_bash_tool
from meteor.tools.base import Tool, ToolAccess, ToolResult
from meteor.types import AccessAction, Boundary, SandboxMode, ToolCallBlock

_PROBE = probe_sandbox()
requires_seatbelt = pytest.mark.skipif(
    not _PROBE.available, reason=f"本机没有可用的 Seatbelt：{_PROBE.reason}"
)


class RecordingApprover:
    """按构造参数批准或拒绝、并记下请求的审批器。"""

    def __init__(self, approve: bool = True) -> None:
        self.approve = approve
        self.requests: list[ApprovalRequest] = []

    async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
        self.requests.append(request)
        if not self.approve:
            return ApprovalResponse(False, (), "recording")
        return ApprovalResponse(True, request.targets, "recording")


def make_ctx(
    workspace: Path,
    *,
    sandbox: Any | None = None,
    mode: SandboxMode = "workspace-write",
    approver: Any | None = None,
    enforced: bool | None = None,
) -> ToolContext:
    """构造 ``ToolContext``；``readonly_enforced`` 默认按提供者级别推导（与装配处同款）。"""
    boundary = Boundary(workspace=workspace, mode=mode)
    is_enforced = (
        sandbox is not None and getattr(sandbox, "level", 1) == 2 if enforced is None else enforced
    )
    engine = PermissionEngine(boundary=boundary, rules=RuleSet(), readonly_enforced=is_enforced)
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
) -> tuple[str, bool]:
    call = ToolCallBlock(
        id="c1", name="bash", arguments_raw=json.dumps({"command": command, **extra})
    )
    result = await execute_tool_call(call, ToolRegistry((make_bash_tool(),)), ctx)
    return result.content, result.is_error


@pytest.fixture
def base() -> Iterator[Path]:
    """工作区与"工作区外"的共同父目录——放 ``/tmp``，避开被放行的 ``/private/var/folders``。"""
    target = Path(tempfile.mkdtemp(prefix="m6-grants-", dir="/tmp"))
    try:
        yield target
    finally:
        shutil.rmtree(target, ignore_errors=True)


@pytest.fixture
def workspace(base: Path) -> Path:
    ws = base / "ws"
    ws.mkdir()
    return ws


@pytest.fixture
def outside(base: Path) -> Path:
    target = base / "outside"
    target.mkdir()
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


@pytest.fixture
def force_probe(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], None]:
    """把 CLI 的探测结论钉死——read-only 语义取决于它，不能依赖跑测试的机器。"""

    def _force(available: bool) -> None:
        from meteor.sandbox import SandboxProbe, resolve_sandbox

        probe = SandboxProbe(
            available=available,
            platform="darwin" if available else "linux",
            reason="macOS Seatbelt 可用（自检通过）" if available else "非 macOS 平台（linux）",
        )
        monkeypatch.setattr(
            "meteor.app.sandbox_wiring.resolve_sandbox",
            lambda: resolve_sandbox(probe=probe),
        )

    return _force


def _connect_cmd(host: str, port: int) -> str:
    """连 ``host:port``。成功打印标记；失败时异常类型名会随 stderr 进工具输出。

    被沙箱拒绝 → ``PermissionError``；放行但没人监听 → ``ConnectionRefusedError``；
    放行且不可达 → ``TimeoutError``。只看类型名就能分辨"沙箱拦的"还是"网络拦的"。
    """
    return (
        "python3 -c \"import socket; "
        f"s = socket.socket(); s.settimeout(2); s.connect(('{host}',{port})); "
        "print(''.join(['M6','NET','OK']))\""
    )


# --------------------------------------------------------------------------- #
# 一、授权只对本次调用有效
# --------------------------------------------------------------------------- #


class TestGrantIsPerCall:
    async def test_policy_is_built_per_call_not_cached(self, workspace: Path, outside: Path) -> None:
        """纯管道用例（不需要沙箱）：策略随每次调用重建，上一次的获批值不会带过来。"""
        seen: list[ToolContext] = []

        async def execute(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
            seen.append(ctx)
            return ToolResult(content="ok")

        tool = Tool(
            name="probe",
            description="记录管道传下来的沙箱策略（测试用）",
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "grant_paths": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["command"],
            },
            execute=execute,
            # 与 bash 同款：opaque + exec，管道才会从参数里取 grant_paths
            access=ToolAccess(action="exec", opaque=True),
        )
        registry = ToolRegistry((tool,))
        approver = RecordingApprover(approve=True)
        granted = outside / "granted.txt"
        # 第 1 级提供者：管道照样生成策略（只是 bash 不包装 argv）——够用来观察"每次重建"。
        provider = NullSandboxProvider()

        first = ToolCallBlock(
            id="c1", name="probe",
            arguments_raw=json.dumps({"command": "x", "grant_paths": [str(granted)]}),
        )
        await execute_tool_call(
            first, registry, make_ctx(workspace, sandbox=provider, approver=approver)
        )
        second = ToolCallBlock(id="c2", name="probe", arguments_raw=json.dumps({"command": "x"}))
        await execute_tool_call(
            second, registry, make_ctx(workspace, sandbox=provider, approver=approver)
        )

        assert len(seen) == 2
        first_policy, second_policy = seen[0].sandbox_policy, seen[1].sandbox_policy
        assert first_policy is not None and second_policy is not None
        # 判定器已把获批值规范化成 realpath（/tmp → /private/tmp），策略原样使用、不再解析一次。
        assert granted.resolve() in first_policy.writable_roots, "获批值应当进本次调用的可写根"
        assert granted.resolve() not in second_policy.writable_roots, (
            "下一次调用不能继承上一次的获批值"
        )

    @requires_seatbelt
    async def test_approved_path_is_writable_only_in_that_call(
        self, workspace: Path, outside: Path
    ) -> None:
        """同一条命令跑三次：获批 → 放行；人拒绝 → 拒绝；不申请 → 沙箱拒绝。"""
        target = outside / "per-call.txt"

        _, is_error = await run_bash(
            f"echo ok > {target}",
            make_ctx(workspace, sandbox=SeatbeltProvider(), approver=RecordingApprover(True)),
            grant_paths=[str(target)],
        )
        assert not is_error
        assert target.read_text(encoding="utf-8").strip() == "ok"

        content, is_error = await run_bash(
            f"echo again > {target}",
            make_ctx(workspace, sandbox=SeatbeltProvider(), approver=RecordingApprover(False)),
            grant_paths=[str(target)],
        )
        assert is_error
        assert "用户拒绝" in content
        assert target.read_text(encoding="utf-8").strip() == "ok", "被拒绝的调用不该改到文件"

        content, is_error = await run_bash(
            f"echo third > {target}", make_ctx(workspace, sandbox=SeatbeltProvider())
        )
        assert is_error
        assert "Operation not permitted" in content, "不申请授权时应当被沙箱拒绝"
        assert target.read_text(encoding="utf-8").strip() == "ok"


# --------------------------------------------------------------------------- #
# 二、拒绝说明里的申请通道
# --------------------------------------------------------------------------- #


@requires_seatbelt
class TestDenialHintOffersGrantChannel:
    async def test_workspace_write_hint_tells_the_model_how_to_apply(
        self, workspace: Path, outside: Path
    ) -> None:
        content, is_error = await run_bash(
            f"echo bad > {outside}/x.txt", make_ctx(workspace, sandbox=SeatbeltProvider())
        )
        assert is_error
        assert "grant_paths" in content, "被拒后模型需要知道可以申请具体值"
        assert "grant_hosts" in content
        assert "一次性授权" in content

    async def test_read_only_hint_does_not_offer_a_useless_channel(
        self, workspace: Path, outside: Path
    ) -> None:
        """只读档位不开放写的申请通道——提示若说"可以申请"，模型就会白跑一轮审批。"""
        content, is_error = await run_bash(
            f"echo bad > {outside}/x.txt",
            make_ctx(workspace, sandbox=SeatbeltProvider(), mode="read-only"),
        )
        assert is_error
        assert "申请授权也不会放行写" in content
        assert "grant_paths" not in content


# --------------------------------------------------------------------------- #
# 三、grant_hosts 端到端
# --------------------------------------------------------------------------- #


@requires_seatbelt
class TestGrantHostsEndToEnd:
    async def test_localhost_grant_unblocks_loopback(
        self, workspace: Path, loopback_port: int
    ) -> None:
        _, is_error = await run_bash(
            _connect_cmd("127.0.0.1", loopback_port),
            make_ctx(workspace, sandbox=SeatbeltProvider()),
        )
        assert is_error, "未获批时回环也连不上"

        content, is_error = await run_bash(
            _connect_cmd("127.0.0.1", loopback_port),
            make_ctx(workspace, sandbox=SeatbeltProvider(), approver=RecordingApprover()),
            grant_hosts=["localhost"],
        )
        assert not is_error, content
        assert "M6NETOK" in content

    async def test_localhost_grant_still_denies_remote_hosts(
        self, workspace: Path, loopback_port: int
    ) -> None:
        """批 ``localhost`` 不等于放行远端：探一个远端地址，必须仍被沙箱拒绝。"""
        content, _ = await run_bash(
            _connect_cmd("8.8.8.8", 9),
            make_ctx(workspace, sandbox=SeatbeltProvider(), approver=RecordingApprover()),
            grant_hosts=["localhost"],
        )
        assert "PermissionError" in content, "批 localhost 不该放行远端主机"
        assert "M6NETOK" not in content

    async def test_specific_remote_host_degrades_to_allow_all_outbound(
        self, workspace: Path, loopback_port: int
    ) -> None:
        """**如实记录**：Seatbelt 只认 ``*`` 与 ``localhost``，批具体远端主机只能落成"放行全部出站"。"""
        content, _ = await run_bash(
            _connect_cmd("8.8.8.8", 9),
            make_ctx(workspace, sandbox=SeatbeltProvider(), approver=RecordingApprover()),
            grant_hosts=["example.com"],
        )
        assert "PermissionError" not in content, "批具体远端主机会放行全部出站——这是本级的局限"
        assert "M6NETOK" not in content


# --------------------------------------------------------------------------- #
# 四、read-only 语义：沙箱可用时由操作系统强制，降级时仍然 ask
# --------------------------------------------------------------------------- #


class TestReadOnlyVerdict:
    """纯判定用例——不需要沙箱，任何机器都能跑。"""

    @staticmethod
    def _decide(mode: SandboxMode, enforced: bool, action: AccessAction = "exec") -> str:
        engine = PermissionEngine(
            boundary=Boundary(workspace=Path("/tmp/m6-ro"), mode=mode),
            rules=RuleSet(),
            readonly_enforced=enforced,
        )
        return engine.decide(AccessRequest("bash", action, paths=("/tmp/m6-ro/a",))).verdict

    def test_exec_is_allowed_when_os_enforced(self) -> None:
        """ADR-0018 的推翻条件在 M6-5 兑现：只读名副其实时 bash 回到 allow。"""
        assert self._decide("read-only", enforced=True) == "allow"

    def test_exec_still_asks_when_degraded(self) -> None:
        """**降级不能放宽判定**——没有沙箱就还是每条命令 ask。"""
        assert self._decide("read-only", enforced=False) == "ask"

    def test_write_is_still_denied_even_when_enforced(self) -> None:
        """写原语在只读档位下不开放申请通道——沙箱可用也不改变这一点。"""
        assert self._decide("read-only", enforced=True, action="write") == "deny"
        assert self._decide("read-only", enforced=False, action="write") == "deny"

    @pytest.mark.parametrize("mode", ["workspace-write", "danger-full-access"])
    def test_other_modes_ignore_the_flag(self, mode: SandboxMode) -> None:
        assert self._decide(mode, enforced=True) == self._decide(mode, enforced=False)

    def test_enforced_reason_says_the_os_enforces(self) -> None:
        engine = PermissionEngine(
            boundary=Boundary(workspace=Path("/tmp/m6-ro"), mode="read-only"),
            rules=RuleSet(),
            readonly_enforced=True,
        )
        decision = engine.decide(AccessRequest("bash", "exec", opaque=True))
        assert decision.verdict == "allow"
        assert "操作系统沙箱强制" in decision.reason


@requires_seatbelt
class TestReadOnlyEnforcedEndToEnd:
    async def test_bash_runs_without_approval_but_cannot_write(
        self, workspace: Path
    ) -> None:
        """零打扰 + 写真的被拒：没有审批器也能跑只读命令，写则被操作系统拦下。"""
        ctx = make_ctx(workspace, sandbox=SeatbeltProvider(), mode="read-only", approver=None)
        content, is_error = await run_bash("echo readonly-ok", ctx)
        assert not is_error, content
        assert "readonly-ok" in content

        content, is_error = await run_bash("echo x > ro.txt", ctx)
        assert is_error
        assert "Operation not permitted" in content
        assert not (workspace / "ro.txt").exists()

    async def test_granted_paths_do_not_become_writable_in_read_only(
        self, workspace: Path, outside: Path
    ) -> None:
        """只读档位下即使批了 grant_paths 也不放行写——``policy_for`` 只在 workspace-write 下放行获批值。"""
        target = outside / "ro-granted.txt"
        approver = RecordingApprover(approve=True)
        content, is_error = await run_bash(
            f"echo x > {target}",
            make_ctx(
                workspace, sandbox=SeatbeltProvider(), mode="read-only", approver=approver
            ),
            grant_paths=[str(target)],
        )
        assert is_error
        assert "Operation not permitted" in content
        assert not target.exists()
        assert approver.requests == [], "只读由操作系统强制时 bash 不该再问人"

    async def test_git_reads_work_but_git_writes_are_denied(self, workspace: Path) -> None:
        """只读档位下 `git status` 照常、`git add` / `git commit` 被操作系统拒绝。

        M6-0 时曾假设"`.git` 在工作区内，所以 `git` 的副作用管不住"——实测不成立：
        只读档位下**没有任何可写根**，连 `.git/index.lock` 都建不出来。
        """
        git = ["git", "-C", str(workspace), "-c", "user.email=t@e.st", "-c", "user.name=t"]
        subprocess.run(["git", "init", "-q", str(workspace)], check=True)
        (workspace / "a.txt").write_text("hello\n", encoding="utf-8")
        subprocess.run([*git, "add", "."], check=True)
        subprocess.run([*git, "commit", "-q", "-m", "init"], check=True)
        (workspace / "b.txt").write_text("new\n", encoding="utf-8")

        ctx = make_ctx(workspace, sandbox=SeatbeltProvider(), mode="read-only")
        content, is_error = await run_bash("git status --porcelain", ctx)
        assert not is_error, content
        assert "?? b.txt" in content, "只读的 git 命令不该被打扰"

        content, is_error = await run_bash("git add b.txt", ctx)
        assert is_error
        assert "Operation not permitted" in content
        content, is_error = await run_bash("git commit -q -m x", ctx)
        assert is_error
        assert "Operation not permitted" in content


class TestReadOnlyDegradedNeverSkips:
    async def test_degraded_read_only_bash_still_asks(self, workspace: Path) -> None:
        """第 1 级 + read-only：没有审批器 → ask 立即拒绝，命令不执行。"""
        content, is_error = await run_bash(
            "echo hi",
            make_ctx(workspace, sandbox=NullSandboxProvider(), mode="read-only", approver=None),
        )
        assert is_error
        assert "需要一次性批准" in content
        assert "Operation not permitted" not in content, "第 1 级没有沙箱，不该出现沙箱拒绝的字样"

    async def test_degraded_read_only_asks_even_with_an_approver(
        self, workspace: Path
    ) -> None:
        approver = RecordingApprover(approve=True)
        _, is_error = await run_bash(
            "echo hi",
            make_ctx(
                workspace, sandbox=NullSandboxProvider(), mode="read-only", approver=approver
            ),
        )
        assert not is_error
        assert approver.requests, "降级时每条命令都要问人——这就是 ask 的证据"

    def test_wiring_derives_enforcement_from_sandbox_level(self, tmp_path: Path) -> None:
        """装配处按**实际生效**的级别决定只读语义；沙箱未接线时保守地保持 ask。"""
        from meteor.agent.handle import AgentHandle
        from meteor.app.permissions import wire_permissions
        from meteor.app.sandbox_wiring import wire_sandbox
        from meteor.sandbox import SandboxProbe, resolve_sandbox
        def build(probe: SandboxProbe | None) -> bool:
            agent = AgentHandle(
                id="root",
                spec=_spec(tmp_path),
                model=cast(Any, FakeModel([])),
                tools=ToolRegistry(),
            )
            if probe is not None:
                wire_sandbox(agent, resolve_sandbox(probe=probe))
            wire_permissions(agent, mode="read-only")
            return bool(getattr(agent.engine, "readonly_enforced", False))

        assert build(SandboxProbe(available=True, platform="darwin", reason="可用")) is True
        assert build(SandboxProbe(available=False, platform="linux", reason="非 macOS")) is False
        assert build(None) is False, "沙箱未接线时必须保持 ask（保守）"

    def test_banner_read_only_label_follows_level(self, tmp_path: Path) -> None:
        from meteor.app.banner import permission_banner_lines
        from meteor.sandbox import SandboxProbe, resolve_sandbox

        boundary = Boundary(workspace=tmp_path, mode="read-only")
        level_two = "\n".join(
            permission_banner_lines(
                boundary,
                resolve_sandbox(probe=SandboxProbe(available=True, platform="darwin", reason="可用")),
            )
        )
        assert "由操作系统沙箱强制" in level_two
        assert "每条命令需批准" not in level_two

        level_one = "\n".join(
            permission_banner_lines(
                boundary,
                resolve_sandbox(
                    probe=SandboxProbe(available=False, platform="linux", reason="非 macOS")
                ),
            )
        )
        assert "每条命令需批准" in level_one
        assert "由操作系统沙箱强制" not in level_one

        unwired = "\n".join(permission_banner_lines(boundary))
        assert "每条命令需批准" in unwired


def _spec(workspace: Path) -> Any:
    from meteor.types import AgentSpec

    return AgentSpec(name="root", model="m", boundary=Boundary(workspace=workspace))


# --------------------------------------------------------------------------- #
# 五、批准的是具体值，不是规则
# --------------------------------------------------------------------------- #


@requires_seatbelt
class TestApproveIsAValueNotARule:
    async def test_approving_one_file_does_not_approve_its_directory(
        self, workspace: Path, outside: Path
    ) -> None:
        app = outside / "app"
        app.mkdir()
        approved = app / "foo.json"
        approved.write_text("{}", encoding="utf-8")
        other = app / "other.txt"

        _, is_error = await run_bash(
            f"echo ok > {approved} && echo bad > {other}",
            make_ctx(workspace, sandbox=SeatbeltProvider(), approver=RecordingApprover()),
            grant_paths=[str(approved)],
        )
        assert is_error, "写同目录的另一个文件必须被拒"
        assert approved.read_text(encoding="utf-8").strip() == "ok", "获批的那个值应当写得进去"
        assert not other.exists(), "批一个文件不等于批它所在的目录"


# --------------------------------------------------------------------------- #
# 六、恢复 / 分叉：档位与沙箱能力保持一致
# --------------------------------------------------------------------------- #


def _ws(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    return workspace


def _argv(tmp_path: Path, fake: Any, *extra: str) -> list[str]:
    return [
        "--base-url", fake.base_url,
        "--workspace", str(_ws(tmp_path)),
        "--state-dir", str(tmp_path / "state"),
        *extra,
    ]


@requires_seatbelt
class TestResumeAndForkKeepEnforcement:
    async def test_resume_and_fork_keep_read_only_enforced(
        self, tmp_path: Path, force_probe: Callable[[bool], None]
    ) -> None:
        """新建、恢复、分叉三条路径都要把"只读由操作系统强制"带上（M4 教训）。"""
        from meteor.context import read_events_readonly
        from meteor.session import list_sessions
        from meteor.testing.script import parse_replies
        from meteor.types import ToolResultEvent

        force_probe(True)

        def script() -> Any:
            return parse_replies(
                [
                    {"tool_calls": [{"id": "c1", "name": "bash",
                                     "arguments": {"command": "echo x > ro.txt"}}]},
                    {"text": "好"},
                ]
            )

        with FakeModel(script()) as fake:
            code = await async_main(
                ["-p", "任务A", "--json", "--permission-mode", "read-only", *_argv(tmp_path, fake)],
                stdout=io.StringIO(),
            )
        assert code == 0

        with FakeModel(parse_replies([{"text": "第二次"}])) as fake2:
            code = await async_main(
                ["-p", "任务B", "--json", "--permission-mode", "read-only", "--resume",
                 *_argv(tmp_path, fake2)],
                stdout=io.StringIO(),
            )
        assert code == 0

        with FakeModel(parse_replies([{"text": "分支"}])) as fake3:
            code = await async_main(
                ["-p", "任务C", "--json", "--permission-mode", "read-only", "--fork-at", "1",
                 *_argv(tmp_path, fake3)],
                stdout=io.StringIO(),
            )
        assert code == 0

        sessions = list_sessions(state_dir=tmp_path / "state")
        assert len(sessions) == 2
        results = [
            event.result.content
            for info in sessions
            for event in read_events_readonly(info.events_path)[0]
            if isinstance(event, ToolResultEvent)
        ]
        assert results, "至少有一条 bash 工具结果"
        assert all("Operation not permitted" in text for text in results), (
            f"恢复 / 分叉之后 read-only 没有被操作系统强制：{results}"
        )
