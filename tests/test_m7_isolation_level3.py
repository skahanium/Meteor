"""M7-14 拦截第 3 级**接口**（ADR-0007 / step-14 施工单）。

验收点：

* 第 3 级**未实装时如实报告**（横幅 + 事件 + 探测原因），不谎称有隔离环境；
* 降级链 3 → 2 → 1 每一级都有用例，且**降级绝不放宽判定**；
* 探测自己坏了也不能掀翻启动（照 M6-2 的纪律）；
* 判定器在第 3 级可用时的行为与第 2 级一致（``readonly_enforced`` 的 ``>= 2``）；
* 既有 M6 沙箱用例零回归（本文件不改动它们，只在别处跑全量时一起验）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast, get_args

import pytest

from meteor.agent import run_agent
from meteor.agent.handle import AgentHandle
from meteor.app.banner import permission_banner_lines
from meteor.app.permissions import wire_permissions
from meteor.app.sandbox_wiring import wire_sandbox
from meteor.cancel import CancelToken
from meteor.context.recovery import validate_log
from meteor.sandbox import (
    ISOLATION_CANDIDATES,
    IsolationProbe,
    NullSandboxProvider,
    SandboxLevel,
    SandboxProbe,
    SandboxStatus,
    SeatbeltProvider,
    probe_isolation,
    resolve_sandbox,
)
from meteor.testing.script import parse_replies
from meteor.testing.scripted import ScriptedProvider
from meteor.tools import create_builtin_registry
from meteor.tools.base import ToolContext, ToolRegistry
from meteor.tools.bash import make_bash_tool
from meteor.tools.shell import apply_sandbox
from meteor.types import AgentSpec, Boundary, SandboxDegradedEvent

_AVAILABLE = SandboxProbe(available=True, platform="darwin", reason="macOS Seatbelt 可用（自检通过）")
_UNAVAILABLE = SandboxProbe(available=False, platform="linux", reason="非 macOS 平台（linux）")
_NOTHING = IsolationProbe(detected=None, platform="darwin", reason="没有找到第 3 级候选后端")
_DOCKER = IsolationProbe(
    detected="docker", platform="darwin", reason="检测到候选后端 docker，但第 3 级（隔离环境）尚未实装——本次会话不启用隔离环境"
)


class _FakeIsolation:
    """测试用的第 3 级提供者：接口同形，``wrap`` 原样返回（不真的起容器）。"""

    def __init__(self, *, usable: bool = True, explode: bool = False, level: int = 3) -> None:
        self._usable = usable
        self._explode = explode
        self._level = level
        self.calls: list[tuple[str, ...]] = []

    @property
    def name(self) -> str:
        return "fake-isolation"

    @property
    def level(self) -> SandboxLevel:
        return cast(SandboxLevel, self._level)

    def available(self) -> bool:
        if self._explode:
            raise RuntimeError("自检炸了")
        return self._usable

    def wrap(self, argv: Any, *, policy: Any) -> tuple[str, ...]:
        self.calls.append(tuple(argv))
        return tuple(argv)

    def describe(self) -> str:
        return "假隔离环境（测试用）已生效"

    def self_check(self) -> bool:
        # 测试桩不真的隔离：用自述式自检声明"可信"，真实提供者要靠 wrap 住一次写入来证明。
        return not getattr(self, "_fails_self_check", False)


def _agent(tmp_path: Path) -> AgentHandle:
    spec = AgentSpec(name="root", model="deepseek-chat", boundary=Boundary(workspace=tmp_path))
    return AgentHandle(
        id="root",
        spec=spec,
        model=cast(Any, ScriptedProvider({})),
        tools=ToolRegistry(),
    )


def _events(agent: AgentHandle) -> list[SandboxDegradedEvent]:
    return [e for e in agent.log.all_events() if isinstance(e, SandboxDegradedEvent)]


class TestLevelType:
    def test_level_literal_now_has_three(self) -> None:
        assert get_args(SandboxLevel) == (1, 2, 3)

    def test_existing_providers_keep_their_levels(self) -> None:
        assert NullSandboxProvider().level == 1
        assert SeatbeltProvider().level == 2


class TestIsolationProbe:
    def test_no_candidate_reports_not_implemented(self) -> None:
        probe = probe_isolation(platform="darwin", which=lambda _name: None)
        assert probe.detected is None
        assert probe.available is False, "没有实装就不能说可用"
        assert "候选后端" in probe.reason
        status = resolve_sandbox(probe=_AVAILABLE, isolation=probe)
        assert "尚未实装" in status.isolation_note, "级别不到 3 时横幅必须写明未实装"

    def test_detected_candidate_is_reported_but_never_enabled(self) -> None:
        probe = probe_isolation(platform="darwin", which=lambda name: "/usr/bin/docker" if name == "docker" else None)
        assert probe.detected == "docker"
        assert probe.available is False, "候选后端只报告、不启用"
        assert "docker" in probe.reason and "尚未实装" in probe.reason

    def test_probe_never_raises(self) -> None:
        def boom(_name: str) -> str | None:
            raise RuntimeError("which 炸了")

        probe = probe_isolation(platform="darwin", which=boom)
        assert probe.detected is None and probe.available is False
        assert "探测抛异常" in probe.reason

    def test_broken_candidates_do_not_raise_either(self) -> None:
        probe = probe_isolation(platform="darwin", candidates=cast(Any, None))
        assert probe.available is False and "探测抛异常" in probe.reason

    def test_default_candidates_cover_the_usual_backends(self) -> None:
        assert "docker" in ISOLATION_CANDIDATES and "podman" in ISOLATION_CANDIDATES


class TestResolveChain:
    def test_level_three_when_a_provider_is_usable(self) -> None:
        status = resolve_sandbox(
            probe=_AVAILABLE, isolation=_NOTHING, isolation_provider=_FakeIsolation()
        )
        assert status.level == 3
        assert status.degraded is False
        assert status.reason == "假隔离环境（测试用）已生效"
        assert "假隔离环境" in status.isolation_note

    def test_three_falls_back_to_two(self) -> None:
        status = resolve_sandbox(probe=_AVAILABLE, isolation=_DOCKER, require_isolation=True)
        assert status.level == 2
        assert status.degraded is True
        assert "第 3 级" in status.degradation_reason and "尚未实装" in status.degradation_reason

    def test_three_falls_back_to_one(self) -> None:
        status = resolve_sandbox(probe=_UNAVAILABLE, isolation=_NOTHING, require_isolation=True)
        assert status.level == 1
        assert status.degraded is True
        reason = status.degradation_reason
        assert "第 3 级" in reason and "尚未实装" in reason, "要求过隔离环境必须留痕"
        assert _UNAVAILABLE.reason in reason, "实际生效的原因也要写"

    def test_two_falls_back_to_one_without_requiring_isolation(self) -> None:
        status = resolve_sandbox(probe=_UNAVAILABLE, isolation=_NOTHING)
        assert status.level == 1 and status.degraded is True

    def test_default_level_two_is_not_degraded(self) -> None:
        """默认会话不要求隔离环境：第 3 级未实装**不算降级**（记了就是谎报）。"""
        status = resolve_sandbox(probe=_AVAILABLE, isolation=_DOCKER)
        assert status.level == 2 and status.degraded is False

    def test_unusable_or_broken_provider_falls_back(self) -> None:
        for provider in (_FakeIsolation(usable=False), _FakeIsolation(explode=True)):
            status = resolve_sandbox(probe=_AVAILABLE, isolation=_NOTHING, isolation_provider=provider)
            assert status.level == 2, "提供者不可用 / 自检炸了都只是降级，不能掀翻启动"

    def test_provider_with_wrong_level_is_not_used(self) -> None:
        status = resolve_sandbox(
            probe=_AVAILABLE, isolation=_NOTHING, isolation_provider=_FakeIsolation(level=2)
        )
        assert status.level == 2, "只有 level == 3 的提供者才算第 3 级"


class TestWiringRecordsDegradation:
    def test_level_one_still_records(self, tmp_path: Path) -> None:
        agent = _agent(tmp_path)
        wire_sandbox(agent, resolve_sandbox(probe=_UNAVAILABLE, isolation=_NOTHING))
        events = _events(agent)
        assert len(events) == 1
        assert events[0].level == 1 and events[0].platform == "linux"

    def test_required_isolation_downgrade_records(self, tmp_path: Path) -> None:
        agent = _agent(tmp_path)
        wire_sandbox(agent, resolve_sandbox(probe=_AVAILABLE, isolation=_DOCKER, require_isolation=True))
        events = _events(agent)
        assert len(events) == 1
        assert events[0].level == 2
        assert "第 3 级" in events[0].reason

    def test_working_isolation_records_nothing(self, tmp_path: Path) -> None:
        agent = _agent(tmp_path)
        wire_sandbox(
            agent,
            resolve_sandbox(
                probe=_AVAILABLE,
                isolation=_NOTHING,
                isolation_provider=_FakeIsolation(),
                require_isolation=True,
            ),
        )
        assert _events(agent) == []

    def test_default_level_two_records_nothing(self, tmp_path: Path) -> None:
        agent = _agent(tmp_path)
        wire_sandbox(agent, resolve_sandbox(probe=_AVAILABLE, isolation=_DOCKER))
        assert _events(agent) == []

    def test_default_path_calls_resolve_without_arguments(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """既有装配处与测试的 monkeypatch 都按**无参**调用 ``resolve_sandbox()``。"""
        calls: list[tuple[Any, ...]] = []

        def fake_resolve(*args: Any, **kwargs: Any) -> SandboxStatus:
            calls.append((args, kwargs))
            return SandboxStatus(provider=NullSandboxProvider(), probe=_UNAVAILABLE)

        monkeypatch.setattr("meteor.app.sandbox_wiring.resolve_sandbox", fake_resolve)
        wire_sandbox(_agent(tmp_path))
        assert calls == [((), {})]


class TestReadonlyEnforced:
    def _enforced(self, tmp_path: Path, status: SandboxStatus | None) -> bool:
        agent = _agent(tmp_path)
        if status is not None:
            wire_sandbox(agent, status)
        wire_permissions(agent, mode="read-only")
        assert agent.engine is not None, "判定器必须真的装上（否则下面的 False 是空过）"
        return bool(getattr(agent.engine, "readonly_enforced", False))

    def test_level_three_behaves_like_level_two(self, tmp_path: Path) -> None:
        status = resolve_sandbox(
            probe=_AVAILABLE, isolation=_NOTHING, isolation_provider=_FakeIsolation()
        )
        assert self._enforced(tmp_path, status) is True

    def test_level_two_still_enforced(self, tmp_path: Path) -> None:
        assert self._enforced(tmp_path, resolve_sandbox(probe=_AVAILABLE, isolation=_NOTHING)) is True

    def test_downgrade_never_relaxes_the_decision(self, tmp_path: Path) -> None:
        assert self._enforced(tmp_path, resolve_sandbox(probe=_UNAVAILABLE, isolation=_NOTHING)) is False
        assert self._enforced(tmp_path, None) is False, "沙箱未接线时必须保持 ask（保守）"


class TestBannerIsHonest:
    def _text(self, tmp_path: Path, status: SandboxStatus | None) -> str:
        return "\n".join(permission_banner_lines(Boundary(workspace=tmp_path), status))

    def test_unimplemented_level_three_is_stated(self, tmp_path: Path) -> None:
        text = self._text(tmp_path, resolve_sandbox(probe=_AVAILABLE, isolation=_NOTHING))
        assert "第 2 级（操作系统沙箱生效）" in text
        assert "第 3 级（隔离环境）" in text and "尚未实装" in text
        assert "隔离环境生效" not in text, "没有实装就不能说隔离环境生效"

    def test_detected_candidate_is_named(self, tmp_path: Path) -> None:
        text = self._text(tmp_path, resolve_sandbox(probe=_AVAILABLE, isolation=_DOCKER))
        assert "docker" in text and "尚未实装" in text

    def test_active_level_three_says_so(self, tmp_path: Path) -> None:
        status = resolve_sandbox(
            probe=_AVAILABLE, isolation=_NOTHING, isolation_provider=_FakeIsolation()
        )
        text = self._text(tmp_path, status)
        assert "第 3 级（隔离环境生效）" in text

    def test_unwired_sandbox_still_says_no_isolation(self, tmp_path: Path) -> None:
        text = self._text(tmp_path, None)
        assert "第 1 级" in text and "尚未实装" in text

    def test_read_only_label_follows_level_three(self, tmp_path: Path) -> None:
        status = resolve_sandbox(
            probe=_AVAILABLE, isolation=_NOTHING, isolation_provider=_FakeIsolation()
        )
        text = "\n".join(
            permission_banner_lines(Boundary(workspace=tmp_path, mode="read-only"), status)
        )
        assert "由隔离环境强制" in text, "第 3 级不能说成操作系统沙箱"
        assert "由操作系统沙箱强制" not in text


class TestSameSeamForBash:
    def test_apply_sandbox_wraps_with_a_level_three_provider(self) -> None:
        provider = _FakeIsolation()
        wrapped = apply_sandbox(("bash", "-c", "ls"), provider, cast(Any, object()))
        assert wrapped == ("bash", "-c", "ls")
        assert provider.calls == [("bash", "-c", "ls")], "bash 的包装接缝不需要知道是第几级"

    async def test_bash_treats_level_three_as_sandboxed(self, tmp_path: Path) -> None:
        provider = _FakeIsolation()
        ctx = ToolContext(
            agent_id="root",
            workspace=tmp_path,
            cancel=CancelToken(),
            boundary=Boundary(workspace=tmp_path),
            sandbox=provider,
            sandbox_policy=cast(Any, object()),
        )
        result = await make_bash_tool().execute(
            {"command": "echo 'Operation not permitted' >&2; exit 1"}, ctx
        )
        assert result.is_error is True
        assert "隔离环境内执行（fake-isolation）" in result.content, "提示要说清是哪一层、哪个后端"
        assert "macOS Seatbelt" not in result.content, "第 3 级不能说成 Seatbelt（谎报后端）"

    async def test_level_two_hint_still_names_seatbelt(self, tmp_path: Path) -> None:
        """第 2 级的提示文案保持不变（既有 M6 用例与用户预期都靠它）。"""

        class _Seatbeltish(_FakeIsolation):
            @property
            def name(self) -> str:
                return "seatbelt"

            @property
            def level(self) -> SandboxLevel:
                return cast(SandboxLevel, 2)

        ctx = ToolContext(
            agent_id="root",
            workspace=tmp_path,
            cancel=CancelToken(),
            boundary=Boundary(workspace=tmp_path),
            sandbox=_Seatbeltish(),
            sandbox_policy=cast(Any, object()),
        )
        result = await make_bash_tool().execute(
            {"command": "echo 'Operation not permitted' >&2; exit 1"}, ctx
        )
        assert "操作系统沙箱内执行（macOS Seatbelt）" in result.content


class TestEndToEnd:
    async def test_a_turn_runs_with_a_level_three_provider(self, tmp_path: Path) -> None:
        """真实 ``run_agent``：第 3 级提供者接上时，一轮 bash 工具调用照常跑完并记账。"""
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        {"tool_calls": [{"name": "bash", "arguments": {"command": "echo hi"}}]},
                        {"text": "跑完了"},
                    ]
                )
            }
        )
        agent = AgentHandle(
            id="root",
            spec=AgentSpec(name="root", model="deepseek-chat", boundary=Boundary(workspace=tmp_path)),
            model=cast(Any, provider),
            tools=create_builtin_registry(),
        )
        agent.add_user_message("跑一条命令")
        isolation = _FakeIsolation()
        wire_sandbox(
            agent,
            resolve_sandbox(
                probe=_AVAILABLE,
                isolation=_NOTHING,
                isolation_provider=isolation,
                require_isolation=True,
            ),
        )

        result = await run_agent(agent)

        assert result.text == "跑完了"
        assert isolation.calls, "bash 的 argv 确实过了第 3 级提供者的 wrap"
        assert _events(agent) == [], "第 3 级生效就不该记降级"
        assert validate_log(agent.log.all_events()) == []


class TestReviewFixes:
    """对照检查（独立审查）补的回归用例。"""

    def test_probe_lets_keyboard_interrupt_through(self) -> None:
        """只捕 ``Exception``：``KeyboardInterrupt`` 必须照常透传（不吞用户的 Ctrl-C）。"""

        def boom(_name: str) -> str | None:
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            probe_isolation(platform="darwin", which=boom)

    def test_provider_whose_level_raises_falls_back(self) -> None:
        """提供者的 ``level`` 属性自己抛异常也只是降级，不掀翻启动。"""

        class _BrokenLevel(_FakeIsolation):
            @property
            def level(self) -> SandboxLevel:
                raise RuntimeError("level 炸了")

        status = resolve_sandbox(
            probe=_AVAILABLE, isolation=_NOTHING, isolation_provider=_BrokenLevel()
        )
        assert status.level == 2

    def test_provider_whose_describe_raises_does_not_crash_the_banner(self) -> None:
        """自述失败只影响文案：横幅与事件照常出得来。"""

        class _BrokenDescribe(_FakeIsolation):
            def describe(self) -> str:
                raise RuntimeError("describe 炸了")

        status = resolve_sandbox(
            probe=_AVAILABLE, isolation=_NOTHING, isolation_provider=_BrokenDescribe()
        )
        assert status.level == 3
        assert "自述失败" in status.reason
        text = "\n".join(permission_banner_lines(Boundary(workspace=Path("/tmp")), status))
        assert "第 3 级（隔离环境生效）" in text

    def test_no_candidate_reason_follows_the_injected_candidates(self) -> None:
        probe = probe_isolation(
            platform="darwin", candidates=("firecracker",), which=lambda _name: None
        )
        assert "firecracker" in probe.reason and "docker" not in probe.reason

    def test_required_isolation_is_honoured_with_an_injected_status(self, tmp_path: Path) -> None:
        """显式要求不能被注入的状态静默吃掉：按要求重建并留痕。"""
        agent = _agent(tmp_path)
        status = resolve_sandbox(probe=_AVAILABLE, isolation=_DOCKER)
        assert status.require_isolation is False

        resolved = wire_sandbox(agent, status, require_isolation=True)

        assert resolved.require_isolation is True
        events = _events(agent)
        assert len(events) == 1 and events[0].level == 2

    def test_three_to_one_downgrade_is_recorded_at_the_wiring_layer(self, tmp_path: Path) -> None:
        agent = _agent(tmp_path)
        wire_sandbox(
            agent,
            resolve_sandbox(probe=_UNAVAILABLE, isolation=_NOTHING, require_isolation=True),
        )
        events = _events(agent)
        assert len(events) == 1
        assert events[0].level == 1
        assert "第 3 级" in events[0].reason

    def test_three_to_two_does_not_relax_the_decision(self, tmp_path: Path) -> None:
        """要求第 3 级、实际拿到第 2 级：只读仍由操作系统强制（判定不放宽）。"""
        status = resolve_sandbox(probe=_AVAILABLE, isolation=_DOCKER, require_isolation=True)
        assert status.level == 2
        agent = _agent(tmp_path)
        wire_sandbox(agent, status)
        wire_permissions(agent, mode="read-only")
        assert agent.engine is not None
        assert bool(agent.engine.readonly_enforced) is True

    def test_not_probed_and_unwired_isolation_texts_differ(self, tmp_path: Path) -> None:
        """"沙箱未接线"与"没探测过第 3 级"是两种事实，文案要分得清。"""
        unwired = "\n".join(permission_banner_lines(Boundary(workspace=tmp_path)))
        not_probed = "\n".join(
            permission_banner_lines(
                Boundary(workspace=tmp_path),
                SandboxStatus(provider=SeatbeltProvider(), probe=_AVAILABLE),
            )
        )
        assert "沙箱未接线" in unwired and "未探测" in not_probed

    def test_injected_provider_skips_the_candidate_probe(self) -> None:
        status = resolve_sandbox(
            probe=_AVAILABLE, isolation_provider=_FakeIsolation()
        )
        assert status.isolation is not None
        assert "未探测候选后端" in status.isolation.reason
