"""M6-3 Seatbelt profile 生成与策略生成（**纯函数**单测）。

验收重点（照 M6-3 施工单）：

* ``render_profile`` 是纯函数：同一个策略渲染出同一段文本，便于快照比对；
* 拒绝根**同时** deny 读与写（读不能做白名单，只能全局放行 + 显式 deny）；
* 可写根的 allow 写在宪法层 deny 之前——**防御性默认**，实测两种顺序都拦得住；
* ``policy_for`` 只对**根**做 ``normalize()``，**被判定的值原样传下去**
  ——不做第二次路径解析（M3 修过的 TOCTOU 同源）；
* 档位第一次影响沙箱：read-only 没有可写根，danger-full-access 可写 ``/``
  但宪法层仍然 deny；
* ``readable_roots`` 不参与渲染——第 2 级不限制读范围，只 deny 宪法层。

真实的 ``sandbox-exec`` 端到端用例在 ``test_m6_sandbox_bash.py``。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from meteor.permission.engine import CONSTITUTIONAL_TARGETS
from meteor.sandbox import (
    NullSandboxProvider,
    SandboxProbe,
    SandboxProvider,
    SeatbeltProvider,
    USER_TEMP_ROOT,
    constitutional_roots,
    policy_for,
    render_profile,
    resolve_sandbox,
)
from meteor.sandbox.policy import classify_hosts
from meteor.types import Boundary, SandboxPolicy


def _lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


# --------------------------------------------------------------------------- #
# render_profile：形状与顺序
# --------------------------------------------------------------------------- #


class TestProfileShape:
    def test_starts_with_version_and_deny_default(self) -> None:
        text = render_profile(SandboxPolicy())
        assert _lines(text)[0] == "(version 1)"
        assert _lines(text)[1] == "(deny default)"

    def test_fixed_allows_are_always_present(self) -> None:
        """M6-1 实测的最小放行集：少了 ``process-fork`` 连 ``echo | tr`` 都失败。"""
        text = render_profile(SandboxPolicy())
        for required in (
            "(allow process-exec)",
            "(allow process-fork)",
            "(allow file-read*)",
            '(allow file-write* (literal "/dev/null"))',
        ):
            assert required in text, f"缺固定放行项：{required}"

    def test_read_is_globally_allowed_not_allowlisted(self) -> None:
        """读白名单在 M6-1 实测会让 ``/bin/echo`` abort——所以只能是全局放行。"""
        text = render_profile(
            SandboxPolicy(readable_roots=(Path("/somewhere"),))
        )
        assert "(allow file-read*)" in text
        assert "/somewhere" not in text, "readable_roots 不参与 Seatbelt 渲染"

    def test_writable_roots_become_subpath_allows(self) -> None:
        text = render_profile(SandboxPolicy(writable_roots=(Path("/ws"), Path("/spill"))))
        assert '(allow file-write* (subpath "/ws"))' in text
        assert '(allow file-write* (subpath "/spill"))' in text

    def test_denied_roots_deny_both_read_and_write(self) -> None:
        text = render_profile(SandboxPolicy(denied_roots=(Path("/secret"),)))
        assert '(deny file-read* (subpath "/secret"))' in text
        assert '(deny file-write* (subpath "/secret"))' in text

    def test_deny_is_emitted_after_allow(self) -> None:
        """可写根的 allow 写在宪法层 deny **之前**——防御性默认，不是正确性要求。

        M6-4 复检实测：两种顺序**都拦得住**（Seatbelt 的 deny 与位置无关），
        见 ``tests/test_m6_sandbox_escape.py::TestProfileSemantics``。
        这里守的是"渲染出来的形状是这一个"，不是"反了就漏"。
        """
        policy = SandboxPolicy(
            writable_roots=(Path("/ws"),), denied_roots=(Path("/ws/secret"),)
        )
        lines = _lines(render_profile(policy))
        last_allow = max(i for i, line in enumerate(lines) if line.startswith("(allow file-write*"))
        first_deny = min(
            i for i, line in enumerate(lines) if line.startswith("(deny file-")
        )
        assert first_deny > last_allow, "渲染形状：宪法层 deny 写在可写 allow 之后"

    def test_profile_ends_with_newline(self) -> None:
        assert render_profile(SandboxPolicy()).endswith("\n")

    def test_same_policy_renders_identical_text(self) -> None:
        """纯函数：便于快照比对，也保证 profile 不会因调用时机不同而抖动。"""
        policy = SandboxPolicy(
            writable_roots=(Path("/ws"),), denied_roots=(Path("/secret"),),
            allowed_hosts=("localhost",),
        )
        assert render_profile(policy) == render_profile(policy)


class TestProfileProcessExec:
    def test_disabling_exec_removes_both_exec_and_fork(self) -> None:
        """``process-exec`` 与 ``process-fork`` 必须成对处理（缺 fork 会连带失败）。"""
        text = render_profile(SandboxPolicy(allow_process_exec=False))
        assert "(allow process-exec)" not in text
        assert "(allow process-fork)" not in text
        assert "(allow file-read*)" in text, "关掉执行不该连带关掉读"


class TestProfileNetwork:
    def test_no_hosts_means_no_network_line(self) -> None:
        """默认拒绝网络：没有 ``allowed_hosts`` 就不出现任何 network 放行。"""
        assert "network" not in render_profile(SandboxPolicy())

    def test_local_hosts_allow_localhost_rule(self) -> None:
        text = render_profile(SandboxPolicy(allowed_hosts=("localhost", "127.0.0.1")))
        assert '(allow network-outbound (remote ip "localhost:*"))' in text
        assert "(allow network-outbound)\n" not in text

    def test_specific_host_degrades_to_allow_all_outbound(self) -> None:
        """Seatbelt 的过滤器只认 ``*`` 与 ``localhost``——具体主机只能落成放行全部出站。

        这比批准的具体值**粗**，是本级沙箱的真实局限（ADR-0022 局限一节）。
        """
        text = render_profile(SandboxPolicy(allowed_hosts=("pypi.org",)))
        assert _lines(text)[-1] == "(allow network-outbound)"

    def test_mixed_hosts_allow_all_outbound(self) -> None:
        text = render_profile(SandboxPolicy(allowed_hosts=("localhost", "pypi.org")))
        assert "(allow network-outbound)" in _lines(text)


class TestClassifyHosts:
    @pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "::1", "0.0.0.0", "LOCALHOST"])
    def test_local_host_names(self, host: str) -> None:
        assert classify_hosts((host,)) == (True, False)

    def test_specific_host_needs_all_outbound(self) -> None:
        assert classify_hosts(("example.com",)) == (False, True)

    def test_empty_needs_nothing(self) -> None:
        assert classify_hosts(()) == (False, False)

    def test_mixed_needs_both(self) -> None:
        assert classify_hosts(("localhost", "example.com")) == (True, True)


# --------------------------------------------------------------------------- #
# policy_for：由判定结论 + Boundary 生成
# --------------------------------------------------------------------------- #


class TestPolicyForModes:
    def test_workspace_write_covers_workspace_extra_roots_and_user_temp(self, tmp_path: Path) -> None:
        spill = tmp_path / "spill"
        policy = policy_for(
            Boundary(workspace=tmp_path), extra_roots=[spill]
        )
        assert tmp_path.resolve() in policy.writable_roots
        assert spill.resolve() in policy.writable_roots
        assert USER_TEMP_ROOT in policy.writable_roots

    def test_read_only_has_no_writable_roots(self, tmp_path: Path) -> None:
        """只读由**操作系统**强制，不再靠判定兜底。"""
        policy = policy_for(
            Boundary(workspace=tmp_path, mode="read-only"),
            granted_paths=("/tmp/approved",),
        )
        assert policy.writable_roots == ()
        assert Path("/tmp/approved") in policy.readable_roots

    def test_danger_full_access_writable_is_root_but_constitutional_still_denied(
        self, tmp_path: Path
    ) -> None:
        policy = policy_for(Boundary(workspace=tmp_path, mode="danger-full-access"))
        assert policy.writable_roots == (Path("/"),)
        assert policy.denied_roots, "宪法层在 danger-full-access 下仍然必须 deny"

    def test_granted_paths_join_writable_roots(self, tmp_path: Path) -> None:
        policy = policy_for(
            Boundary(workspace=tmp_path), granted_paths=("/tmp/approved",)
        )
        assert Path("/tmp/approved") in policy.writable_roots

    def test_granted_path_inside_constitutional_root_is_dropped(self, tmp_path: Path) -> None:
        """防御纵深：宪法层目标即使出现在获批值里也必须剔除，避免策略自相矛盾。"""
        secret = CONSTITUTIONAL_TARGETS[0][0]
        policy = policy_for(Boundary(workspace=tmp_path), granted_paths=(str(secret),))
        assert secret.resolve() not in policy.writable_roots

    def test_granted_paths_are_not_resolved_a_second_time(self, tmp_path: Path) -> None:
        """**不做第二次路径解析**（TOCTOU 同源）：被判定的值原样进策略。"""
        raw = "/tmp/m6-not-resolved/../kept-verbatim"
        policy = policy_for(Boundary(workspace=tmp_path), granted_paths=(raw,))
        assert Path(raw) in policy.writable_roots

    def test_hosts_come_from_boundary_plus_grants(self, tmp_path: Path) -> None:
        boundary = Boundary(workspace=tmp_path, allowed_hosts=("localhost",))
        policy = policy_for(boundary, granted_hosts=("pypi.org",))
        assert policy.allowed_hosts == ("localhost", "pypi.org")

    def test_process_exec_defaults_to_true(self, tmp_path: Path) -> None:
        assert policy_for(Boundary(workspace=tmp_path)).allow_process_exec is True


class TestPolicyNormalization:
    def test_symlinked_workspace_becomes_realpath(self, tmp_path: Path) -> None:
        """M6-1 实测：``subpath`` 按**解析后**的路径匹配，``/tmp`` 必须写成 ``/private/tmp``。"""
        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "link"
        link.symlink_to(real)
        policy = policy_for(Boundary(workspace=link))
        assert real.resolve() in policy.writable_roots
        assert link not in policy.writable_roots

    def test_constitutional_extra_is_normalized_and_included(self, tmp_path: Path) -> None:
        real = tmp_path / "sessions"
        real.mkdir()
        link = tmp_path / "sessions-link"
        link.symlink_to(real)
        roots = constitutional_roots([(link, "会话日志")])
        assert real.resolve() in roots

    def test_hardcoded_constitutional_targets_are_all_present(self) -> None:
        roots = constitutional_roots()
        for path, _ in CONSTITUTIONAL_TARGETS:
            assert path.resolve() in roots

    def test_constitutional_roots_are_realpaths(self) -> None:
        for root in constitutional_roots():
            assert root == root.resolve()


# --------------------------------------------------------------------------- #
# 提供者与状态
# --------------------------------------------------------------------------- #


class TestSeatbeltProvider:
    def test_satisfies_the_protocol(self) -> None:
        assert isinstance(SeatbeltProvider(), SandboxProvider)

    def test_level_is_two(self) -> None:
        assert SeatbeltProvider().level == 2

    def test_name_is_seatbelt(self) -> None:
        assert SeatbeltProvider().name == "seatbelt"

    def test_wrap_produces_sandbox_exec_invocation(self) -> None:
        argv = ("bash", "-c", "ls")
        wrapped = SeatbeltProvider(Path("/usr/bin/sandbox-exec")).wrap(
            argv, policy=SandboxPolicy(writable_roots=(Path("/ws"),))
        )
        assert wrapped[0] == "/usr/bin/sandbox-exec"
        assert wrapped[1] == "-p"
        assert '(allow file-write* (subpath "/ws"))' in wrapped[2]
        assert wrapped[3] == "--"
        assert wrapped[4:] == argv, "被包装的命令必须原样跟在 -- 之后"

    def test_available_follows_the_executable(self, tmp_path: Path) -> None:
        assert SeatbeltProvider(tmp_path / "nope").available() is False
        target = tmp_path / "sandbox-exec"
        target.write_text("x", encoding="utf-8")
        assert SeatbeltProvider(target).available() is True

    def test_describe_names_the_executable(self) -> None:
        assert "/usr/bin/sandbox-exec" in SeatbeltProvider().describe()


class TestResolvePicksProvider:
    def test_available_probe_wires_seatbelt(self) -> None:
        status = resolve_sandbox(
            probe=SandboxProbe(available=True, platform="darwin", reason="可用")
        )
        assert status.level == 2
        assert isinstance(status.provider, SeatbeltProvider)
        assert "Seatbelt" in status.reason

    def test_unavailable_probe_degrades_to_null(self) -> None:
        status = resolve_sandbox(
            probe=SandboxProbe(available=False, platform="linux", reason="非 macOS 平台（linux）")
        )
        assert status.level == 1
        assert isinstance(status.provider, NullSandboxProvider)
        assert status.reason == "非 macOS 平台（linux）"

    def test_explicit_downgrade_does_not_claim_probe_reason(self) -> None:
        """有人显式塞一个第 1 级提供者时，``reason`` 不能把探测结论当成生效级别。"""
        from meteor.sandbox import SandboxStatus

        status = SandboxStatus(
            provider=NullSandboxProvider(),
            probe=SandboxProbe(available=True, platform="darwin", reason="可用"),
        )
        assert status.level == 1
        assert status.reason != "可用"
        assert "第 1 级" in status.reason
