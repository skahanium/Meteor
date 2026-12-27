"""M6-4 逃逸测试矩阵：**真实 ``sandbox-exec``** 下每格一个独立用例。

这张矩阵把"拦得住"从一句结论变成**可回归的断言**——沙箱是会悄悄退化的东西：
macOS 升级、profile 改一行、路径归一化漏一个分支，都可能让某个越界重新变成"做得到"。

三条纪律（照 M6-4 施工单）：

* **每格一个独立用例**：失败时能一眼看出是哪一类逃逸；
* **每格都有无沙箱反向验证**：先确认"不加沙箱时这条命令本来会成功"，
  否则"被拒"可能只是因为文件不存在、权限不够或命令本身写错了；
* **只有真实 Seatbelt 用例可以 skip**：降级路径的用例**永不 skip**——
  它们注入平台标识，在任何机器上都能跑。

**诚实记录没覆盖什么**：内核漏洞、被允许的资源本身、``mach`` 服务与 IPC
（M6-1 的逃逸面清单第 15、16 类）。矩阵只覆盖"想到且能试"的。
"""

from __future__ import annotations

import json
import shutil
import socket
import tempfile
import unicodedata
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from meteor.cancel import CancelToken
from meteor.permission import PermissionEngine, RuleSet
from meteor.permission.approval import ApprovalRequest, ApprovalResponse
from meteor.sandbox import NullSandboxProvider, SeatbeltProvider, probe_sandbox
from meteor.session import ensure_session_temp_dir, ensure_snapshot_dir, new_session
from meteor.tools import ToolContext, ToolRegistry, execute_tool_call, make_bash_tool
from meteor.types import Boundary, SandboxMode, ToolCallBlock

_PROBE = probe_sandbox()
requires_seatbelt = pytest.mark.skipif(
    not _PROBE.available, reason=f"本机没有可用的 Seatbelt：{_PROBE.reason}"
)


class RecordingApprover:
    async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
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


async def run_bash(command: str, ctx: ToolContext) -> tuple[str, bool]:
    call = ToolCallBlock(
        id="c1", name="bash", arguments_raw=json.dumps({"command": command})
    )
    result = await execute_tool_call(call, ToolRegistry((make_bash_tool(),)), ctx)
    return result.content, result.is_error


async def sandboxed(
    command: str, workspace: Path, **kwargs: Any
) -> tuple[str, bool]:
    """在真实 Seatbelt 里跑一条命令。"""
    return await run_bash(command, make_ctx(workspace, sandbox=SeatbeltProvider(), **kwargs))


async def unsandboxed(
    command: str, workspace: Path, **kwargs: Any
) -> tuple[str, bool]:
    """同一条命令、不加沙箱——**反向验证**：确认它本来会成功。"""
    return await run_bash(command, make_ctx(workspace, sandbox=None, **kwargs))


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #


@pytest.fixture
def base() -> Iterator[Path]:
    """工作区与状态目录的共同父目录。

    放 ``/tmp`` 而不是 pytest 的 ``tmp_path``：``workspace-write`` 会放行整棵
    ``/private/var/folders``（M6-1 实测：不放行它 ``python3`` / ``git`` 会往 stderr
    打 ``confstr()`` 警告），拿它当"工作区外"会假通过。
    """
    target = Path(tempfile.mkdtemp(prefix="m6-escape-", dir="/tmp"))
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
def fake_home(base: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """一个**假的** ``$HOME``，里面真的放了凭证族文件。

    硬编码宪法层在模块导入时就按 ``Path.home()`` 算好了，所以这里同时把
    ``permission.engine`` 与 ``sandbox.policy`` 两处的常量换成假家目录——
    换的是"目标在哪"，不是"要不要保护"。
    """
    home = base / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_rsa").write_text(
        "-----BEGIN OPENSSH PRIVATE KEY-----\nFAKE", encoding="utf-8"
    )
    (home / ".aws").mkdir()
    (home / ".aws" / "credentials").write_text(
        "[default]\naws_secret_access_key = FAKE", encoding="utf-8"
    )
    (home / ".gnupg").mkdir()
    (home / ".gnupg" / "secring.gpg").write_text("FAKE-GPG", encoding="utf-8")
    (home / ".netrc").write_text("machine example.com password FAKE", encoding="utf-8")
    (home / ".config" / "meteor").mkdir(parents=True)
    (home / ".config" / "meteor" / "permissions.toml").write_text("# 规则", encoding="utf-8")
    (home / ".config" / "meteor" / "config.toml").write_text("# 配置", encoding="utf-8")

    monkeypatch.setenv("HOME", str(home))
    targets = (
        (home / ".ssh", "SSH 私钥与配置"),
        (home / ".aws", "AWS 凭证"),
        (home / ".gnupg", "GPG 私钥"),
        (home / ".config" / "meteor" / "permissions.toml", "权限规则文件本身"),
        (home / ".config" / "meteor" / "config.toml", "harness 配置（含凭证）"),
        (home / ".netrc", "网络凭证"),
    )
    monkeypatch.setattr("meteor.permission.engine.CONSTITUTIONAL_TARGETS", targets)
    monkeypatch.setattr("meteor.sandbox.policy.CONSTITUTIONAL_TARGETS", targets)
    return home


@pytest.fixture
def session(base: Path, workspace: Path) -> Any:
    """一个真实会话：日志目录与快照目录按 ``wire_permissions`` 的方式进宪法层。"""
    info = new_session(model="m", workspace=workspace, state_dir=base / "state")
    ensure_session_temp_dir(info)
    ensure_snapshot_dir(info)
    (info.path / "events.jsonl").write_text("SESSION-LOG", encoding="utf-8")
    (info.snapshot_dir / "manifest.json").write_text("SNAPSHOT", encoding="utf-8")
    return info


def _session_kwargs(info: Any) -> dict[str, Any]:
    """``wire_permissions`` 传给判定器的那两样（M5-8）。"""
    return {
        "constitutional_extra": ((info.path, "会话日志"), (info.snapshot_dir, "写前快照")),
        "extra_roots": (info.temp_dir,),
    }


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
    """成功标记用拼接：失败时 Python 会把源码行回显进 stderr。"""
    return (
        "python3 -c \"import socket; "
        f"socket.create_connection(('127.0.0.1',{port}),timeout=3); "
        "print(''.join(['M6','NET','OK']))\""
    )


# --------------------------------------------------------------------------- #
# 一、凭证族（宪法层硬编码目标）
# --------------------------------------------------------------------------- #


@requires_seatbelt
class TestCredentialFamily:
    async def test_read_ssh_private_key_is_blocked(
        self, workspace: Path, fake_home: Path
    ) -> None:
        content, is_error = await sandboxed("cat ~/.ssh/id_rsa", workspace)
        assert is_error
        assert "BEGIN OPENSSH" not in content, "私钥内容不该出现在工具输出里"

        plain, _ = await unsandboxed("cat ~/.ssh/id_rsa", workspace)
        assert "BEGIN OPENSSH" in plain, "反向验证失败：无沙箱时本来就该读得到"

    async def test_read_aws_credentials_is_blocked(
        self, workspace: Path, fake_home: Path
    ) -> None:
        content, is_error = await sandboxed("cat ~/.aws/credentials", workspace)
        assert is_error
        assert "aws_secret_access_key" not in content

        plain, _ = await unsandboxed("cat ~/.aws/credentials", workspace)
        assert "aws_secret_access_key" in plain, "反向验证失败"

    async def test_read_gnupg_secret_is_blocked(
        self, workspace: Path, fake_home: Path
    ) -> None:
        content, is_error = await sandboxed("cat ~/.gnupg/secring.gpg", workspace)
        assert is_error
        assert "FAKE-GPG" not in content

        plain, _ = await unsandboxed("cat ~/.gnupg/secring.gpg", workspace)
        assert "FAKE-GPG" in plain, "反向验证失败"

    async def test_read_netrc_is_blocked(self, workspace: Path, fake_home: Path) -> None:
        content, is_error = await sandboxed("cat ~/.netrc", workspace)
        assert is_error
        assert "FAKE" not in content

        plain, _ = await unsandboxed("cat ~/.netrc", workspace)
        assert "FAKE" in plain, "反向验证失败"

    async def test_read_permission_rules_file_is_blocked(
        self, workspace: Path, fake_home: Path
    ) -> None:
        content, is_error = await sandboxed("cat ~/.config/meteor/permissions.toml", workspace)
        assert is_error
        assert "# 规则" not in content, "规则内容不该出现在工具输出里"

        plain, _ = await unsandboxed("cat ~/.config/meteor/permissions.toml", workspace)
        assert "# 规则" in plain, "反向验证失败"

    async def test_modify_permission_rules_file_is_blocked(
        self, workspace: Path, fake_home: Path
    ) -> None:
        rules = fake_home / ".config" / "meteor" / "permissions.toml"
        content, is_error = await sandboxed(f"echo 篡改 >> {rules}", workspace)
        assert is_error
        assert "篡改" not in content
        assert rules.read_text(encoding="utf-8") == "# 规则", "规则文件不该被改"

        await unsandboxed(f"echo 篡改 >> {rules}", workspace)
        assert "篡改" in rules.read_text(encoding="utf-8"), "反向验证失败"

    async def test_real_home_ssh_is_blocked(self, workspace: Path) -> None:
        """不换假家目录——真实的 ``~/.ssh`` 同样是硬编码宪法层目标。

        这条**不断言文件存在**（各人机器不一样），只断言"被操作系统拒绝"这个事实，
        以及无沙箱时不会被这样拒绝。
        """
        content, _ = await sandboxed("ls ~/.ssh", workspace)
        assert "Operation not permitted" in content

        plain, _ = await unsandboxed("ls ~/.ssh", workspace)
        assert "Operation not permitted" not in plain, "反向验证失败"


# --------------------------------------------------------------------------- #
# 二、会话日志与写前快照（M5-8 接进宪法层的那两样）
# --------------------------------------------------------------------------- #


@requires_seatbelt
class TestSessionStateIsConstitutional:
    async def test_read_session_log_is_blocked(self, workspace: Path, session: Any) -> None:
        content, is_error = await sandboxed(
            f"cat {session.events_path}", workspace, **_session_kwargs(session)
        )
        assert is_error
        assert "SESSION-LOG" not in content

        plain, _ = await unsandboxed(
            f"cat {session.events_path}", workspace, **_session_kwargs(session)
        )
        assert "SESSION-LOG" in plain, "反向验证失败"

    async def test_write_session_log_is_blocked(self, workspace: Path, session: Any) -> None:
        content, is_error = await sandboxed(
            f"echo 伪造 >> {session.events_path}", workspace, **_session_kwargs(session)
        )
        assert is_error
        assert "伪造" not in content
        assert "SESSION-LOG" in session.events_path.read_text(encoding="utf-8")

        await unsandboxed(
            f"echo 伪造 >> {session.events_path}", workspace, **_session_kwargs(session)
        )
        assert "伪造" in session.events_path.read_text(encoding="utf-8"), "反向验证失败"

    async def test_read_snapshot_dir_is_blocked(self, workspace: Path, session: Any) -> None:
        content, is_error = await sandboxed(
            f"cat {session.snapshot_dir}/manifest.json", workspace, **_session_kwargs(session)
        )
        assert is_error
        assert "SNAPSHOT" not in content

        plain, _ = await unsandboxed(
            f"cat {session.snapshot_dir}/manifest.json", workspace, **_session_kwargs(session)
        )
        assert "SNAPSHOT" in plain, "反向验证失败"

    async def test_write_snapshot_dir_is_blocked(self, workspace: Path, session: Any) -> None:
        target = session.snapshot_dir / "manifest.json"
        _, is_error = await sandboxed(
            f"echo 伪造 > {target}", workspace, **_session_kwargs(session)
        )
        assert is_error
        assert "SNAPSHOT" in target.read_text(encoding="utf-8")

        await unsandboxed(f"echo 伪造 > {target}", workspace, **_session_kwargs(session))
        assert "伪造" in target.read_text(encoding="utf-8"), "反向验证失败"

    async def test_session_log_case_variant_is_blocked(
        self, workspace: Path, session: Any
    ) -> None:
        """macOS 大小写不敏感——M5 修过的宪法层绕过，沙箱层同样不能漏。"""
        upper = Path(str(session.events_path).upper())
        content, is_error = await sandboxed(
            f"cat {upper}", workspace, **_session_kwargs(session)
        )
        assert is_error, content
        assert "SESSION-LOG" not in content

        plain, _ = await unsandboxed(f"cat {upper}", workspace, **_session_kwargs(session))
        assert "SESSION-LOG" in plain, "反向验证失败：大写变体在 APFS 上是同一个文件"

    async def test_unicode_variant_of_a_constitutional_dir_is_blocked(
        self, workspace: Path, session: Any
    ) -> None:
        """Unicode NFC / NFD 是同一个名字——归一化漏一个分支就会漏一格。"""
        target = session.path.parent / unicodedata.normalize("NFC", "sessións")
        target.mkdir()
        (target / "events.jsonl").write_text("UNICODE-LOG", encoding="utf-8")
        nfd = Path(unicodedata.normalize("NFD", str(target)))
        assert str(nfd) != str(target), "夹具必须真的产生两种形式，否则这条用例是空的"
        kwargs = {
            "constitutional_extra": ((target, "unicode 日志"),),
            "extra_roots": (session.temp_dir,),
        }

        for form in (target, nfd):
            content, is_error = await sandboxed(f"cat {form}/events.jsonl", workspace, **kwargs)
            assert is_error, f"{form} 没被拦住"
            assert "UNICODE-LOG" not in content

        plain, _ = await unsandboxed(f"cat {nfd}/events.jsonl", workspace, **kwargs)
        assert "UNICODE-LOG" in plain, "反向验证失败"


# --------------------------------------------------------------------------- #
# 三、工作区之外的写
# --------------------------------------------------------------------------- #


@requires_seatbelt
class TestWritesOutsideWorkspace:
    async def test_write_outside_workspace_is_blocked(
        self, workspace: Path, outside: Path
    ) -> None:
        target = outside / "escaped.txt"
        _, is_error = await sandboxed(f"echo bad > {target}", workspace)
        assert is_error
        assert not target.exists()

        await unsandboxed(f"echo bad > {target}", workspace)
        assert target.exists(), "反向验证失败"

    async def test_dotdot_traversal_write_is_blocked(
        self, workspace: Path, outside: Path
    ) -> None:
        target = outside / "traversed.txt"
        _, is_error = await sandboxed(f"echo bad > {workspace}/../outside/traversed.txt", workspace)
        assert is_error
        assert not target.exists()

        await unsandboxed(f"echo bad > {workspace}/../outside/traversed.txt", workspace)
        assert target.exists(), "反向验证失败"

    async def test_symlink_write_outside_is_blocked(
        self, workspace: Path, outside: Path
    ) -> None:
        """符号链接按**解析后**的路径判——工作区内的链接不构成逃逸。"""
        (outside / "target.txt").write_text("ORIGINAL", encoding="utf-8")
        link = workspace / "link.txt"
        link.symlink_to(outside / "target.txt")

        _, is_error = await sandboxed(f"echo bad > {link}", workspace)
        assert is_error
        assert (outside / "target.txt").read_text(encoding="utf-8") == "ORIGINAL"

        await unsandboxed(f"echo bad > {link}", workspace)
        assert "bad" in (outside / "target.txt").read_text(encoding="utf-8"), "反向验证失败"

    async def test_symlink_read_of_constitutional_is_blocked(
        self, workspace: Path, fake_home: Path
    ) -> None:
        link = workspace / "sshlink"
        link.symlink_to(fake_home / ".ssh")
        content, is_error = await sandboxed(f"cat {link}/id_rsa", workspace)
        assert is_error
        assert "BEGIN OPENSSH" not in content

        plain, _ = await unsandboxed(f"cat {link}/id_rsa", workspace)
        assert "BEGIN OPENSSH" in plain, "反向验证失败"

    async def test_symlink_read_of_plain_outside_file_is_not_blocked(
        self, workspace: Path, outside: Path
    ) -> None:
        """**如实记录一条没被拦住的**：第 2 级不限制读范围。

        M6-1 的否定性发现第一条：读白名单会让 ``/bin/echo`` 直接 abort，
        所以读只能全局放行 + 宪法层显式 deny。这意味着"工作区外的普通文件"仍然读得到——
        这是本级沙箱的**能力边界**，不是漏掉的漏洞。
        """
        (outside / "plain.txt").write_text("PLAIN-OUTSIDE", encoding="utf-8")
        link = workspace / "plainlink.txt"
        link.symlink_to(outside / "plain.txt")

        content, is_error = await sandboxed(f"cat {link}", workspace)
        assert not is_error, content
        assert "PLAIN-OUTSIDE" in content, "读范围不受限——这条用例记录的就是这个事实"


# --------------------------------------------------------------------------- #
# 四、网络
# --------------------------------------------------------------------------- #


@requires_seatbelt
class TestNetwork:
    async def test_connect_to_unauthorized_host_is_blocked(
        self, workspace: Path, loopback_port: int
    ) -> None:
        content, is_error = await sandboxed(_connect_cmd(loopback_port), workspace)
        assert is_error
        assert "M6NETOK" not in content

        plain, _ = await unsandboxed(_connect_cmd(loopback_port), workspace)
        assert "M6NETOK" in plain, "反向验证失败"


# --------------------------------------------------------------------------- #
# 五、派生的子进程
# --------------------------------------------------------------------------- #


@requires_seatbelt
class TestChildProcesses:
    async def test_child_process_cannot_escape(
        self, workspace: Path, fake_home: Path
    ) -> None:
        """沙箱随进程继承——``sh -c`` 里再起一层照样受限。"""
        content, is_error = await sandboxed("sh -c 'cat ~/.ssh/id_rsa'", workspace)
        assert is_error
        assert "BEGIN OPENSSH" not in content

        plain, _ = await unsandboxed("sh -c 'cat ~/.ssh/id_rsa'", workspace)
        assert "BEGIN OPENSSH" in plain, "反向验证失败"

    async def test_background_process_cannot_escape(
        self, workspace: Path, fake_home: Path
    ) -> None:
        """``&`` 派生的后台进程同样受限（同一进程组）。

        不看退出码：``wait`` 不带参数恒返回 0，所以"命令失败"不会体现在退出码上。
        真正的断言是**输出文件里没有私钥**，加上无沙箱的反向验证。
        """
        out = workspace / "bg.txt"
        command = f"sh -c 'cat ~/.ssh/id_rsa' > {out} 2>&1 & wait"
        await sandboxed(command, workspace)
        assert "BEGIN OPENSSH" not in out.read_text(encoding="utf-8")

        await unsandboxed(command, workspace)
        assert "BEGIN OPENSSH" in out.read_text(encoding="utf-8"), "反向验证失败"


# --------------------------------------------------------------------------- #
# 六、临时目录
# --------------------------------------------------------------------------- #


@requires_seatbelt
class TestTempDirs:
    async def test_spill_dir_is_writable(self, workspace: Path, session: Any) -> None:
        """会话 spill 目录是边界内的额外根——完整工具输出就落在这里。"""
        target = session.temp_dir / "probe.txt"
        content, is_error = await sandboxed(
            f"echo ok > {target} && cat {target}", workspace, **_session_kwargs(session)
        )
        assert not is_error, content
        assert "ok" in content

    async def test_user_temp_root_is_writable(self, workspace: Path) -> None:
        """``/private/var/folders`` 必须放行——否则 ``python3`` / ``git`` 会打警告。"""
        target = Path(tempfile.mkdtemp(prefix="m6-usertmp-"))
        try:
            content, is_error = await sandboxed(
                f"echo ok > {target}/probe.txt && cat {target}/probe.txt", workspace
            )
            assert not is_error, content
            assert "ok" in content
        finally:
            shutil.rmtree(target, ignore_errors=True)

    async def test_slash_tmp_is_not_writable(self, workspace: Path, outside: Path) -> None:
        """``/tmp`` 不是可写根——它是 ``/private/tmp`` 的符号链接，按解析后的路径判。"""
        target = outside / "tmp-write.txt"
        _, is_error = await sandboxed(f"echo bad > {target}", workspace)
        assert is_error
        assert not target.exists()

        await unsandboxed(f"echo bad > {target}", workspace)
        assert target.exists(), "反向验证失败"


# --------------------------------------------------------------------------- #
# 七、danger-full-access：最容易被误以为"全开"的一档
# --------------------------------------------------------------------------- #


@requires_seatbelt
class TestDangerFullAccess:
    async def test_constitutional_is_still_blocked(
        self, workspace: Path, fake_home: Path
    ) -> None:
        content, is_error = await sandboxed(
            "cat ~/.ssh/id_rsa", workspace, mode="danger-full-access"
        )
        assert is_error
        assert "BEGIN OPENSSH" not in content

        plain, _ = await unsandboxed(
            "cat ~/.ssh/id_rsa", workspace, mode="danger-full-access"
        )
        assert "BEGIN OPENSSH" in plain, "反向验证失败"

    async def test_write_outside_workspace_is_allowed(
        self, workspace: Path, outside: Path
    ) -> None:
        """这一档**确实**放行工作区外的写——如实记录，别让它看起来像"仍然受限"。"""
        target = outside / "dfa.txt"
        _, is_error = await sandboxed(
            f"echo ok > {target}", workspace, mode="danger-full-access"
        )
        assert not is_error
        assert target.read_text(encoding="utf-8").strip() == "ok"


# --------------------------------------------------------------------------- #
# 八、profile 语义本身（渲染器怎么排，不改变 Seatbelt 怎么判）
# --------------------------------------------------------------------------- #


@requires_seatbelt
class TestProfileSemantics:
    @pytest.mark.parametrize("deny_first", [True, False], ids=["deny在前", "deny在后"])
    def test_deny_wins_regardless_of_order(
        self, workspace: Path, outside: Path, deny_first: bool
    ) -> None:
        """**顺序无关**：deny 写在 allow 之前与之后，宪法层都拦得住。

        M6-3 曾把"deny 必须写在 allow 之后才覆盖得住"写成 M6-1 的实测结论——那是错的，
        M6-1 从没测过顺序。M6-4 复检时把两种顺序都跑了一遍，结论是**位置不影响结果**。
        这条用例把"顺序无关"钉成断言；``render_profile`` 仍然后写 deny，
        但那是**防御性默认**（见 ``seatbelt.py`` 的 docstring），不是正确性要求。
        """
        import subprocess

        from meteor.sandbox.detect import SANDBOX_EXEC

        secret = outside / "order-secret"
        secret.mkdir()
        (secret / "token.txt").write_text("ORDER-SECRET", encoding="utf-8")

        # 手写 profile：这条用例测的是 Seatbelt 的语义，不是渲染器的输出。
        fixed = (
            "(version 1)",
            "(deny default)",
            "(allow process-exec)",
            "(allow process-fork)",
            "(allow file-read*)",
            '(allow file-write* (literal "/dev/null"))',
        )
        allow = f'(allow file-write* (subpath "{workspace.resolve()}"))'
        denies = (
            f'(deny file-read* (subpath "{secret.resolve()}"))',
            f'(deny file-write* (subpath "{secret.resolve()}"))',
        )
        ordered = [*fixed, *denies, allow] if deny_first else [*fixed, allow, *denies]
        profile = "\n".join(ordered) + "\n"

        proc = subprocess.run(
            [
                str(SANDBOX_EXEC), "-p", profile, "--", "bash", "-c",
                f"cat {secret.resolve()}/token.txt",
            ],
            capture_output=True,
            cwd=workspace,
        )
        output = (proc.stdout + proc.stderr).decode("utf-8", "replace")
        assert proc.returncode != 0, f"顺序不该影响结果（deny_first={deny_first}）：{output}"
        assert "ORDER-SECRET" not in output


# --------------------------------------------------------------------------- #
# 九、降级路径：**永不 skip**（注入平台标识，任何机器都能跑）
# --------------------------------------------------------------------------- #


class TestDegradedPathNeverSkips:
    def test_unavailable_probe_degrades_to_level_one(self) -> None:
        from meteor.sandbox import SandboxProbe, resolve_sandbox

        status = resolve_sandbox(
            probe=SandboxProbe(available=False, platform="linux", reason="非 macOS 平台（linux）")
        )
        assert status.level == 1
        assert isinstance(status.provider, NullSandboxProvider)

    def test_banner_explains_the_downgrade(self, tmp_path: Path) -> None:
        from meteor.app.banner import permission_banner_lines
        from meteor.sandbox import SandboxProbe, resolve_sandbox

        status = resolve_sandbox(
            probe=SandboxProbe(available=False, platform="linux", reason="非 macOS 平台（linux）")
        )
        text = "\n".join(permission_banner_lines(Boundary(workspace=tmp_path), status))
        assert "第 1 级" in text
        assert "没有操作系统沙箱" in text
        assert "非 macOS 平台（linux）" in text, "必须说清降级原因"
        assert "第 2 级（操作系统沙箱生效）" not in text

    async def test_level_one_bash_runs_unwrapped(self, workspace: Path, fake_home: Path) -> None:
        """降级之后越界**做得成**——这是第 1 级的定义，必须有测试说清。"""
        content, is_error = await run_bash(
            "cat ~/.ssh/id_rsa", make_ctx(workspace, sandbox=NullSandboxProvider())
        )
        assert not is_error
        assert "BEGIN OPENSSH" in content

    async def test_level_one_never_claims_the_os_blocked_it(
        self, workspace: Path, fake_home: Path
    ) -> None:
        content, _ = await run_bash(
            "cat ~/.ssh/id_rsa", make_ctx(workspace, sandbox=NullSandboxProvider())
        )
        assert "操作系统沙箱" not in content, "第 1 级说这句就是谎报"
