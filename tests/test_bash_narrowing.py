"""M3-6 bash 收窄：子进程拿不到的东西就用不了（ADR-0007 第 1 级）。

这一步最容易犯的错是"改了 spawn_kwargs() 以为收窄了"——它根本不含 env。
所以这里用**真实子进程**跑 ``env``，断言输出里确实没有密钥，而不是只测辅助函数。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, cast

import pytest

from meteor.cancel import CancelToken
from meteor.tools import ToolContext, ToolRegistry, execute_tool_call, make_bash_tool
from meteor.tools.shell import (
    ENV_ALLOWLIST,
    SENSITIVE_EXACT,
    SENSITIVE_PREFIXES,
    PosixBashProvider,
    WindowsPowerShellProvider,
    child_env_from,
)
from meteor.types import ToolCallBlock


def make_ctx(workspace: Path) -> ToolContext:
    return ToolContext(agent_id="root", workspace=workspace, cancel=CancelToken())


def bash_call(command: str) -> ToolCallBlock:
    import json
    return ToolCallBlock(id="c1", name="bash", arguments_raw=json.dumps({"command": command}))


async def run_bash(command: str, workspace: Path) -> str:
    result = await execute_tool_call(
        bash_call(command), ToolRegistry((make_bash_tool(),)), make_ctx(workspace)
    )
    return result.content


class TestChildEnvHelper:
    def test_whitelist_keeps_essentials(self) -> None:
        env = child_env_from({"PATH": "/bin", "HOME": "/home/u", "LANG": "C.UTF-8"})
        assert env == {"PATH": "/bin", "HOME": "/home/u", "LANG": "C.UTF-8"}

    def test_unlisted_variables_are_dropped(self) -> None:
        """白名单而非黑名单：没列出来的一律不传。"""
        env = child_env_from({"PATH": "/bin", "MY_CUSTOM_SECRET": "x", "CI": "true"})
        assert "MY_CUSTOM_SECRET" not in env
        assert "CI" not in env

    @pytest.mark.parametrize(
        "key",
        [
            "DEEPSEEK_API_KEY",
            "METEOR_API_KEY",
            "AWS_SECRET_ACCESS_KEY",
            "GITHUB_TOKEN",
            "OPENAI_API_KEY",
            "SSH_AUTH_SOCK",
        ],
    )
    def test_sensitive_variables_never_pass(self, key: str) -> None:
        """即使敏感变量被加进白名单，也必须被剔除（双保险）。"""
        env = child_env_from({"PATH": "/bin", key: "super-secret"})
        assert key not in env
        assert env == {"PATH": "/bin"}

    def test_allowlist_and_sensitive_lists_do_not_conflict(self) -> None:
        """白名单里不该有任何会被敏感规则剔除的项——否则两处规则互相矛盾。"""
        for name in ENV_ALLOWLIST:
            assert not name.startswith(SENSITIVE_PREFIXES), f"{name} 同时在白名单与敏感前缀里"
            assert name not in SENSITIVE_EXACT, f"{name} 同时在白名单与敏感精确匹配里"

    def test_windows_keys_are_case_insensitive(self) -> None:
        """Windows 环境变量大小写不敏感：``path`` 与 ``PATH`` 应同等对待。"""
        env = child_env_from({"Path": "C:\\Windows"})
        assert env == {"Path": "C:\\Windows"}


class TestProvidersImplementChildEnv:
    def test_posix_provider_returns_whitelisted_env(self) -> None:
        env = PosixBashProvider().child_env()
        assert isinstance(env, dict)
        assert set(env) <= set(ENV_ALLOWLIST)

    def test_windows_provider_returns_whitelisted_env(self) -> None:
        env = WindowsPowerShellProvider().child_env()
        assert isinstance(env, dict)
        assert set(env) <= set(ENV_ALLOWLIST)

    def test_both_providers_exclude_secrets(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-secret")
        for provider in (PosixBashProvider(), WindowsPowerShellProvider()):
            assert "DEEPSEEK_API_KEY" not in provider.child_env()


@pytest.mark.skipif(sys.platform.startswith("win"), reason="POSIX bash 集成测试")
class TestRealSubprocessNarrowing:
    """用真实子进程验证：这是唯一能证明"真的收窄了"的方式。"""

    async def test_api_key_not_in_child_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-leaked-key-12345")
        monkeypatch.setenv("METEOR_API_KEY", "meteor-secret-67890")
        output = await run_bash("env", tmp_path)
        assert "sk-leaked-key-12345" not in output
        assert "meteor-secret-67890" not in output
        assert "DEEPSEEK_API_KEY" not in output

    async def test_custom_variable_not_passed(self, tmp_path: Path,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("METEOR_TEST_CANARY", "canary-value")
        output = await run_bash("env", tmp_path)
        assert "canary-value" not in output

    async def test_path_and_home_survive(self, tmp_path: Path) -> None:
        """剔太狠会让一半命令跑不起来——PATH 与 HOME 必须保留。"""
        output = await run_bash("env", tmp_path)
        assert "PATH=" in output
        assert "HOME=" in output

    async def test_real_toolchain_still_works(self, tmp_path: Path) -> None:
        """用真实命令冒烟：收窄不能把工具链搞坏。"""
        output = await run_bash("python3 -c 'print(1+1)'", tmp_path)
        assert "2" in output

    async def test_cwd_is_workspace(self, tmp_path: Path) -> None:
        output = await run_bash("pwd", tmp_path)
        assert str(tmp_path.resolve()) in output


class TestHonestyOfLevel:
    """诚实性：第 1 级保证不了子进程不读 ~/.ssh——文档与提示必须说清楚。"""

    def test_bash_description_mentions_structured_primitives(self) -> None:
        tool = make_bash_tool()
        assert "read_file" in tool.description

    def test_bash_declares_opaque_exec(self) -> None:
        tool = make_bash_tool()
        assert tool.access is not None
        assert tool.access.opaque is True, "bash 必须诚实声明无法静态解析"

    def test_child_env_still_passes_home(self) -> None:
        """这条测试记录一个**已知局限**：传 HOME 就等于保留读 ~/.ssh 的能力。

        第 1 级（收窄）防不住这个——它只能限制"没给的东西"。M6-3/M6-4 之后，
        **第二道**（操作系统沙箱）会真的拒绝子进程读 ``~/.ssh``
        （见 ``tests/test_m6_sandbox_escape.py``）；但第一道仍然必须传 HOME，
        不传的话一半命令跑不起来。这条断言存在是为了让"两层各管一段"
        在代码里有据可查，而不是悄悄消失。
        """
        env = child_env_from({"HOME": "/home/user", "PATH": "/bin"})
        assert "HOME" in env


class TestStartupBanner:
    """启动提示必须与实现一致——防止"以为有沙箱其实没有"（原则 3）。"""

    def test_banner_states_level_one(self, tmp_path: Path) -> None:
        """未接线沙箱时必须如实说第 1 级，并说清收窄防不住已有权限。"""
        from meteor.app.banner import permission_banner_lines
        from meteor.types import Boundary

        lines = permission_banner_lines(Boundary(workspace=tmp_path))
        text = "\n".join(lines)
        assert "第 1 级" in text
        assert "沙箱未接线" in text, "必须说明沙箱没接线，不能假装有"
        assert "能读 ~/.ssh" in text, "必须说明收窄防不住已有权限"

    def test_banner_reports_actual_level_not_probe(self, tmp_path: Path) -> None:
        """显式降级时仍然必须显示第 1 级。

        这是 ADR-0007 代价第三条点名的失败模式："以为有沙箱其实没有"。
        M6-3 起 ``resolve_sandbox`` 探测通过就接第 2 级，所以这条只对
        "有人显式塞了第 1 级提供者"的状态成立——但只要成立，横幅就不能撒谎。
        """
        from meteor.app.banner import permission_banner_lines
        from meteor.sandbox import NullSandboxProvider, SandboxProbe, SandboxStatus
        from meteor.types import Boundary

        status = SandboxStatus(
            provider=NullSandboxProvider(),
            probe=SandboxProbe(
                available=True,
                platform="darwin",
                reason="macOS Seatbelt 可用（自检通过）",
            ),
        )
        lines = permission_banner_lines(Boundary(workspace=tmp_path), status)
        text = "\n".join(lines)
        assert "第 1 级" in lines[0]
        assert "第 2 级（操作系统沙箱生效）" not in text, "探测可用不等于生效——不能声称第 2 级"
        assert "第 1 级" in status.reason, "必须说明为什么还是第 1 级"

    def test_banner_shows_current_mode(self, tmp_path: Path) -> None:
        from meteor.app.banner import permission_banner_lines
        from meteor.types import Boundary

        text = "\n".join(permission_banner_lines(Boundary(workspace=tmp_path)))
        assert "workspace-write" in text
        assert "默认" in text

    def test_banner_warns_on_danger_full_access(self, tmp_path: Path) -> None:
        """danger-full-access 是合法档位，但必须醒目提示它跳过了什么。"""
        from meteor.app.banner import permission_banner_lines
        from meteor.types import Boundary

        lines = permission_banner_lines(
            Boundary(workspace=tmp_path, mode="danger-full-access")
        )
        text = "\n".join(lines)
        assert "danger-full-access" in text
        assert "跳过" in text

    def test_banner_escapes_unknown_mode(self, tmp_path: Path) -> None:
        """未知档位（未来新增）也要安全渲染，不能让方括号破坏 rich 标记。"""
        from meteor.app.banner import permission_banner_lines
        from meteor.types import Boundary

        lines = permission_banner_lines(
            Boundary(workspace=tmp_path, mode=cast(Any, "custom[evil]"))
        )
        assert any("custom" in line for line in lines)
