"""M6-2 沙箱接口、能力探测与降级骨架。

验收重点（照 M6-2 施工单）：

* **探测永不抛异常**——注入"会抛异常的探测源"也要返回降级，而不是掀翻启动；
* **降级不是错误**——探测失败后启动照常、会话照常、横幅如实说明；
* **横幅报告实际生效的级别，不是探测结果**——探测到 Seatbelt 可用但第 2 级
  未接线时仍必须显示第 1 级（ADR-0007 代价第三条："以为有沙箱其实没有"）；
* **降级留痕**——生效级别是第 1 级时日志里有一条 ``SandboxDegradedEvent``；
* **恢复 / 分叉后一致**（M4 教训：恢复 / 分叉曾丢压缩配置）。
"""

from __future__ import annotations

import io
from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path

import pytest

from meteor.agent.handle import AgentHandle
from meteor.app.cli import async_main
from meteor.app.sandbox_wiring import wire_sandbox
from meteor.cancel import CancelToken
from meteor.context.assembler import DefaultContextAssembler
from meteor.sandbox import (
    NullSandboxProvider,
    SandboxProbe,
    SandboxProvider,
    SandboxStatus,
    SandboxUnavailable,
    probe_sandbox,
    resolve_sandbox,
)
from meteor.sandbox.base import SandboxLevel
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies
from meteor.tools import create_builtin_registry
from meteor.types import (
    AgentSpec,
    Boundary,
    ModelRequest,
    ModelStreamEvent,
    SandboxDegradedEvent,
    SandboxPolicy,
)


class _NullProvider:
    """不该被调用的模型提供者——本文件的接线测试不需要真的调模型。"""

    def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncIterator[ModelStreamEvent]:
        raise AssertionError("本测试不应调用模型")


@pytest.fixture
def make_agent(tmp_path: Path) -> Callable[[], AgentHandle]:
    def _make() -> AgentHandle:
        spec = AgentSpec(
            name="root",
            model="deepseek-chat",
            boundary=Boundary(workspace=tmp_path),
        )
        return AgentHandle(
            id="root",
            spec=spec,
            model=_NullProvider(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
        )

    return _make

# --------------------------------------------------------------------------- #
# 探测：四种不可用 + 永不抛异常
# --------------------------------------------------------------------------- #


class TestProbeNeverRaises:
    """探测自己坏了不能掀翻启动——所有失败路径都返回"不可用 + 可读原因"。"""

    def test_non_darwin_platform_is_unavailable(self) -> None:
        probe = probe_sandbox(platform="linux", executable=Path("/nonexistent"))
        assert probe.available is False
        assert probe.platform == "linux"
        assert "非 macOS" in probe.reason

    def test_missing_executable_is_unavailable(self, tmp_path: Path) -> None:
        probe = probe_sandbox(platform="darwin", executable=tmp_path / "nope")
        assert probe.available is False
        assert "找不到 sandbox-exec" in probe.reason

    def test_non_executable_file_is_unavailable(self, tmp_path: Path) -> None:
        target = tmp_path / "sandbox-exec"
        target.write_text("not executable", encoding="utf-8")
        target.chmod(0o644)
        probe = probe_sandbox(platform="darwin", executable=target)
        assert probe.available is False
        assert "不可执行" in probe.reason

    def test_self_check_failure_is_unavailable(self, tmp_path: Path) -> None:
        target = tmp_path / "sandbox-exec"
        target.write_text("x", encoding="utf-8")
        target.chmod(0o755)

        def failing(_: Path) -> None:
            raise SandboxUnavailable("自检失败（exit 1）：boom")

        probe = probe_sandbox(platform="darwin", executable=target, self_check=failing)
        assert probe.available is False
        assert "自检失败" in probe.reason

    def test_self_check_timeout_is_unavailable(self, tmp_path: Path) -> None:
        target = tmp_path / "sandbox-exec"
        target.write_text("x", encoding="utf-8")
        target.chmod(0o755)

        def timing_out(_: Path) -> None:
            raise SandboxUnavailable("自检超时（10.0 秒）")

        probe = probe_sandbox(platform="darwin", executable=target, self_check=timing_out)
        assert probe.available is False
        assert "超时" in probe.reason

    def test_arbitrary_exception_from_probe_source_is_swallowed(self) -> None:
        """注入一个"会抛任意异常"的探测源——仍然必须返回降级。"""

        def exploding(_: Path) -> None:
            raise RuntimeError("探测源炸了")

        probe = probe_sandbox(
            platform="darwin", executable=Path("/usr/bin/sandbox-exec"), self_check=exploding
        )
        assert probe.available is False
        assert "探测抛异常" in probe.reason
        assert "RuntimeError" in probe.reason

    def test_exception_from_path_probe_is_swallowed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """连 ``exists()`` 自己抛异常都要被接住——探测的契约是"永不抛异常"。"""

        def exploding(self: Path) -> bool:
            raise OSError("stat 失败")

        monkeypatch.setattr(Path, "exists", exploding)
        probe = probe_sandbox(platform="darwin", executable=Path("/usr/bin/sandbox-exec"))
        assert probe.available is False
        assert "探测抛异常" in probe.reason
        assert "OSError" in probe.reason

    def test_success_path_reports_available(self, tmp_path: Path) -> None:
        target = tmp_path / "sandbox-exec"
        target.write_text("x", encoding="utf-8")
        target.chmod(0o755)
        probe = probe_sandbox(platform="darwin", executable=target, self_check=lambda _: None)
        assert probe.available is True
        assert "可用" in probe.reason


# --------------------------------------------------------------------------- #
# 状态：横幅报告的是实际生效的级别
# --------------------------------------------------------------------------- #


class TestStatusReportsActualLevel:
    def test_resolve_wires_seatbelt_when_probe_available(self) -> None:
        """M6-3 起探测通过就真的用第 2 级——不再停留在"探测可用但未接线"。"""
        from meteor.sandbox import SeatbeltProvider

        status = resolve_sandbox(
            probe=SandboxProbe(available=True, platform="darwin", reason="可用")
        )
        assert status.level == 2
        assert isinstance(status.provider, SeatbeltProvider)

    def test_resolve_degrades_to_null_when_probe_unavailable(self) -> None:
        status = resolve_sandbox(
            probe=SandboxProbe(available=False, platform="linux", reason="非 macOS 平台（linux）")
        )
        assert status.level == 1
        assert isinstance(status.provider, NullSandboxProvider)

    def test_reason_describes_the_active_provider(self) -> None:
        status = resolve_sandbox(
            probe=SandboxProbe(available=True, platform="darwin", reason="可用")
        )
        assert "Seatbelt" in status.reason

    def test_reason_uses_probe_reason_when_unavailable(self) -> None:
        status = resolve_sandbox(
            probe=SandboxProbe(available=False, platform="linux", reason="非 macOS 平台（linux）")
        )
        assert status.reason == "非 macOS 平台（linux）"

    def test_explicit_downgrade_never_reports_probe_as_effective(self) -> None:
        """有人显式塞第 1 级提供者时，``reason`` 不能把"探测可用"当成生效级别。"""
        status = SandboxStatus(
            provider=NullSandboxProvider(),
            probe=SandboxProbe(available=True, platform="darwin", reason="可用"),
        )
        assert status.level == 1
        assert status.reason != "可用"


class _FakeLevelTwoProvider:
    """第 2 级提供者的替身——M6-2 没有真实现，用它验证横幅的另一侧文案。"""

    @property
    def name(self) -> str:
        return "seatbelt"

    @property
    def level(self) -> SandboxLevel:
        return 2

    def available(self) -> bool:
        return True

    def wrap(self, argv: Sequence[str], *, policy: SandboxPolicy) -> tuple[str, ...]:
        del policy
        return ("sandbox-exec", "--", *argv)

    def describe(self) -> str:
        return "macOS Seatbelt 已生效"


class TestBannerHasBothVariants:
    """横幅两种文案各一个用例——两种都不撒谎。"""

    def test_level_two_variant_says_sandbox_is_active(self, tmp_path: Path) -> None:
        from meteor.app.banner import permission_banner_lines

        status = SandboxStatus(
            provider=_FakeLevelTwoProvider(),
            probe=SandboxProbe(available=True, platform="darwin", reason="可用"),
        )
        text = "\n".join(permission_banner_lines(Boundary(workspace=tmp_path), status))
        assert "第 2 级（操作系统沙箱生效）" in text
        assert "越界做不到" in text
        assert "能读 ~/.ssh" not in text, "第 2 级生效时不该再说子进程能读 ~/.ssh"

    def test_level_one_variant_says_no_sandbox(self, tmp_path: Path) -> None:
        from meteor.app.banner import permission_banner_lines

        status = resolve_sandbox(
            probe=SandboxProbe(available=False, platform="linux", reason="非 macOS 平台（linux）")
        )
        text = "\n".join(permission_banner_lines(Boundary(workspace=tmp_path), status))
        assert "第 1 级" in text
        assert "没有操作系统沙箱" in text
        assert "能读 ~/.ssh" in text
        assert "非 macOS 平台（linux）" in text, "必须说清降级原因"


# --------------------------------------------------------------------------- #
# 提供者：第 1 级原样返回 argv
# --------------------------------------------------------------------------- #


class TestNullProvider:
    def test_satisfies_the_protocol(self) -> None:
        assert isinstance(NullSandboxProvider(), SandboxProvider)

    def test_level_is_one(self) -> None:
        assert NullSandboxProvider().level == 1

    def test_always_available(self) -> None:
        assert NullSandboxProvider().available() is True

    def test_wrap_returns_argv_unchanged(self) -> None:
        argv = ("bash", "-c", "ls -la")
        wrapped = NullSandboxProvider().wrap(argv, policy=SandboxPolicy())
        assert wrapped == argv
        assert isinstance(wrapped, tuple)

    def test_describe_is_honest_about_no_sandbox(self) -> None:
        text = NullSandboxProvider().describe()
        assert "~/.ssh" in text, "必须说清第 1 级防不住已有权限"

    def test_level_type_is_the_declared_literal(self) -> None:
        level: SandboxLevel = NullSandboxProvider().level
        assert level in (1, 2)


# --------------------------------------------------------------------------- #
# 接线：降级留痕
# --------------------------------------------------------------------------- #


class TestWiringRecordsDegradedEvent:
    def test_level_one_records_event(self, make_agent: Callable[[], AgentHandle]) -> None:
        agent = make_agent()
        status = wire_sandbox(
            agent,
            resolve_sandbox(
                probe=SandboxProbe(available=False, platform="linux", reason="非 macOS")
            ),
        )
        assert status.level == 1
        assert agent.sandbox is status
        events = [e for e in agent.log.all_events() if isinstance(e, SandboxDegradedEvent)]
        assert len(events) == 1
        assert events[0].platform == "linux"
        assert events[0].level == 1
        assert events[0].reason == "非 macOS"

    def test_event_is_not_projected_into_context(
        self, make_agent: Callable[[], AgentHandle]
    ) -> None:
        """降级事件只进日志，不进模型上下文（与 ``ModelDegradedEvent`` 同款）。"""
        agent = make_agent()
        wire_sandbox(
            agent,
            resolve_sandbox(
                probe=SandboxProbe(available=False, platform="linux", reason="非 macOS")
            ),
        )
        request = DefaultContextAssembler().assemble(
            agent.log, agent.id, agent.spec, agent.tools.specs()
        )
        assert request.messages == (), "沙箱状态不该出现在模型看到的消息里"


# --------------------------------------------------------------------------- #
# 端到端：真实启动 + 恢复 / 分叉一致
# --------------------------------------------------------------------------- #


def _ws(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    return workspace


def _argv(tmp_path: Path, fake: FakeModel, *extra: str) -> list[str]:
    return [
        "--base-url",
        fake.base_url,
        "--workspace",
        str(_ws(tmp_path)),
        "--state-dir",
        str(tmp_path / "state"),
        *extra,
    ]


@pytest.fixture
def force_probe(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], None]:
    """把 CLI 的探测结论钉死——降级路径的端到端用例不能依赖跑测试的机器。

    M6-3 起 ``resolve_sandbox`` 探测通过就真的接第 2 级，所以在有 Seatbelt 的机器上
    "启动后必然有一条降级事件"不再成立。**该测的是接线，不是本机能力**。
    """

    def _force(available: bool) -> None:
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


class TestRealStartupAndResume:
    async def test_banner_reports_level_one_when_degraded(
        self, tmp_path: Path, force_probe: Callable[[bool], None]
    ) -> None:
        """真实启动一次，确认横幅打印的级别与生效级别一致（不是只测格式化函数）。"""
        force_probe(False)
        with FakeModel(parse_replies([{"text": "好"}])) as fake:
            out = io.StringIO()
            code = await async_main(["-p", "任务", *_argv(tmp_path, fake)], stdout=out)
        assert code == 0
        text = out.getvalue()
        assert "拦截级别" in text, "真实启动必须打印拦截级别"
        assert "第 1 级" in text
        assert "第 2 级（操作系统沙箱生效）" not in text
        assert "非 macOS 平台（linux）" in text, "必须说清降级原因"

    async def test_banner_reports_level_two_when_seatbelt_wired(
        self, tmp_path: Path, force_probe: Callable[[bool], None]
    ) -> None:
        force_probe(True)
        with FakeModel(parse_replies([{"text": "好"}])) as fake:
            out = io.StringIO()
            code = await async_main(["-p", "任务", *_argv(tmp_path, fake)], stdout=out)
        assert code == 0
        text = out.getvalue()
        assert "第 2 级（操作系统沙箱生效）" in text
        assert "能读 ~/.ssh" not in text, "第 2 级生效时不该再说子进程能读 ~/.ssh"

    async def test_degraded_event_lands_in_session_log(
        self, tmp_path: Path, force_probe: Callable[[bool], None]
    ) -> None:
        from meteor.context import read_events_readonly
        from meteor.session import list_sessions

        force_probe(False)
        with FakeModel(parse_replies([{"text": "好"}])) as fake:
            out = io.StringIO()
            code = await async_main(["-p", "任务", "--json", *_argv(tmp_path, fake)], stdout=out)
        assert code == 0
        info = list_sessions(state_dir=tmp_path / "state")[0]
        events, _ = read_events_readonly(info.events_path)
        assert any(isinstance(e, SandboxDegradedEvent) for e in events), "降级必须留痕"

    async def test_no_degraded_event_when_level_two(
        self, tmp_path: Path, force_probe: Callable[[bool], None]
    ) -> None:
        """第 2 级生效时不该记降级事件——记了就是谎报。"""
        from meteor.context import read_events_readonly
        from meteor.session import list_sessions

        force_probe(True)
        with FakeModel(parse_replies([{"text": "好"}])) as fake:
            out = io.StringIO()
            code = await async_main(["-p", "任务", "--json", *_argv(tmp_path, fake)], stdout=out)
        assert code == 0
        info = list_sessions(state_dir=tmp_path / "state")[0]
        events, _ = read_events_readonly(info.events_path)
        assert not any(isinstance(e, SandboxDegradedEvent) for e in events)

    async def test_resume_keeps_sandbox_status_consistent(
        self, tmp_path: Path, force_probe: Callable[[bool], None]
    ) -> None:
        """恢复会话后沙箱状态与横幅保持一致（M4 教训：恢复曾丢压缩配置）。"""
        from meteor.session import list_sessions

        force_probe(False)
        with FakeModel(parse_replies([{"text": "第一次"}])) as fake:
            await async_main(["-p", "任务A", "--json", *_argv(tmp_path, fake)], stdout=io.StringIO())
        session_id = list_sessions(state_dir=tmp_path / "state")[0].session_id

        with FakeModel(parse_replies([{"text": "第二次"}])) as fake2:
            out = io.StringIO()
            code = await async_main(
                ["-p", "任务B", "--json", "--resume", *_argv(tmp_path, fake2)], stdout=out
            )
        assert code == 0
        # 恢复路径同样装沙箱状态：日志里再记一条（每次会话启动都如实留痕）。
        from meteor.context import read_events_readonly

        events, _ = read_events_readonly(
            tmp_path / "state" / "sessions" / session_id / "events.jsonl"
        )
        assert sum(1 for e in events if isinstance(e, SandboxDegradedEvent)) == 2

    async def test_fork_keeps_sandbox_status_consistent(
        self, tmp_path: Path, force_probe: Callable[[bool], None]
    ) -> None:
        from meteor.context import read_events_readonly
        from meteor.session import list_sessions

        force_probe(False)
        with FakeModel(parse_replies([{"text": "第一次"}])) as fake:
            await async_main(["-p", "任务A", "--json", *_argv(tmp_path, fake)], stdout=io.StringIO())

        with FakeModel(parse_replies([{"text": "分支"}])) as fake2:
            out = io.StringIO()
            code = await async_main(
                ["-p", "任务B", "--json", "--fork-at", "1", *_argv(tmp_path, fake2)], stdout=out
            )
        assert code == 0
        # 源会话与分支都必须各自留痕——分支不能因为是"复制来的"就丢掉沙箱状态。
        sessions = list_sessions(state_dir=tmp_path / "state")
        assert len(sessions) == 2
        for info in sessions:
            events, _ = read_events_readonly(info.events_path)
            assert any(isinstance(e, SandboxDegradedEvent) for e in events), (
                f"会话 {info.session_id} 缺少沙箱状态留痕"
            )

    async def test_resume_and_fork_keep_bash_sandboxed(
        self, tmp_path: Path, force_probe: Callable[[bool], None]
    ) -> None:
        """恢复 / 分叉之后 ``bash`` 仍然走沙箱（M4 教训：恢复 / 分叉曾丢配置）。

        用"读 ``~/.ssh`` 被操作系统拒绝"当探针——判定会放行这条命令
        （opaque 且没申请越界值），所以拒绝只可能来自沙箱。
        **需要真实 Seatbelt**：这里断言的是"操作系统真的拦住了"，不是接线。
        """
        from meteor.context import read_events_readonly
        from meteor.session import list_sessions
        from meteor.types import ToolResultEvent

        if not probe_sandbox().available:
            pytest.skip(f"本机没有可用的 Seatbelt：{probe_sandbox().reason}")

        force_probe(True)
        script = parse_replies(
            [
                {"tool_calls": [{"id": "c1", "name": "bash",
                                 "arguments": {"command": "ls ~/.ssh"}}]},
                {"text": "好"},
            ]
        )
        with FakeModel(script) as fake:
            code = await async_main(
                ["-p", "任务A", "--json", *_argv(tmp_path, fake)], stdout=io.StringIO()
            )
        assert code == 0

        with FakeModel(parse_replies([{"text": "分支"}])) as fake2:
            code = await async_main(
                ["-p", "任务B", "--json", "--fork-at", "1", *_argv(tmp_path, fake2)],
                stdout=io.StringIO(),
            )
        assert code == 0

        base = list_sessions(state_dir=tmp_path / "state")
        assert len(base) == 2
        results = [
            event.result.content
            for info in base
            for event in read_events_readonly(info.events_path)[0]
            if isinstance(event, ToolResultEvent)
        ]
        assert results, "两次会话都该各有一条 bash 工具结果"
        assert all("Operation not permitted" in text for text in results), (
            f"分叉后的 bash 没有走沙箱：{results}"
        )
