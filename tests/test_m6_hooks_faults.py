"""M6-7 故障注入矩阵：钩子以各种方式坏掉时，会话必须继续、行为可预期、拒绝被记录。

**每格一个独立用例，且全部在真实 ``run_agent`` 下验证**（不是只测 ``HookRegistry``）——
M4 的教训是单测全绿但默认路径没走通。

| 注入点 | 断言 |
|---|---|
| 闸门型钩子抛异常 | 该次操作被拒绝；会话继续；``HookEvent.error`` 记原因 |
| 闸门型钩子超时 | 同上（超时默认 5 秒，**拍的**；测试注入 0.05 秒） |
| 闸门型钩子返回垃圾 | 按"没有结论"处理 → 拒绝；不按默认值放行 |
| 闸门型钩子返回"放行" | 救不回已被判定拒绝的操作 |
| 观察型钩子抛异常 / 超时 | 工具照常执行、turn 照常结束；只记 ``HookEvent.error`` |
| 同一 ``point`` 多个钩子 | 按注册顺序依次触发；任一闸门型拒绝即拒绝 |
| 钩子内部死循环（纯 CPU） | 超时生效（钩子在工作线程里跑，主循环才计时得动） |
| 钩子取消（``CancelError``） | 透传，不被当成失败；不吞掉取消 |
| 钩子并发（并行工具调用） | 各自独立触发，不互相污染 |
| 恢复 / 分叉会话 | 钩子配置保持一致；不重放历史钩子 |

装载期（配置解析、入口导入、工作区外校验）在 ``tests/test_m6_hooks_loading.py``。
本文件不需要沙箱，任何平台都能跑。
"""

from __future__ import annotations

import asyncio
import io
import json
import threading
import uuid
from pathlib import Path
from typing import Any

import pytest

from meteor.agent import AgentHandle, run_agent
from meteor.app.cli import async_main
from meteor.app.permissions import wire_permissions
from meteor.app.turn import run_turn_with_sigint
from meteor.cancel import CancelError, CancelToken
from meteor.context import validate_log
from meteor.hooks import DEFAULT_HOOK_TIMEOUT, HookOutcome, HookRegistry
from meteor.model import ChatCompletionsProvider
from meteor.session import list_sessions
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies
from meteor.tools import create_builtin_registry
from meteor.types import (
    AgentSpec,
    Boundary,
    HookEvent,
    HookPayload,
    ToolResultEvent,
    Usage,
)

_UNSET = object()


class FaultHook:
    """可注入各种故障的钩子（抛异常 / 睡过超时 / 返回垃圾 / 拒绝）。"""

    def __init__(
        self,
        name: str,
        point: str,
        *,
        kind: str = "gate",
        deny: str | None = None,
        error: BaseException | None = None,
        sleep: float = 0.0,
        returns: Any = _UNSET,
    ) -> None:
        self._name = name
        self._point = point
        self._kind = kind
        self.deny = deny
        self.error = error
        self.sleep = sleep
        self.returns = returns
        self.calls: list[HookPayload] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def point(self) -> Any:
        return self._point

    @property
    def kind(self) -> Any:
        return self._kind

    async def run(self, payload: HookPayload, cancel: CancelToken) -> Any:
        self.calls.append(payload)
        if self.error is not None:
            raise self.error
        if self.sleep:
            await asyncio.sleep(self.sleep)
        if self.returns is not _UNSET:
            return self.returns
        return HookOutcome(deny_reason=self.deny)


class BusyLoopHook:
    """**纯 CPU 死循环**：不 await、不让出。

    这样的钩子如果跑在事件循环里，``wait_for`` 的计时器永远没机会触发——
    只有把它放进工作线程（M6-7），超时才可能生效。``stop`` 由测试在断言之后置位，
    把那个线程放出来（线程杀不掉，只能让它自己收工）。
    """

    def __init__(
        self, name: str, point: str, stop: threading.Event, finished: threading.Event
    ) -> None:
        self._name = name
        self._point = point
        self.stop = stop
        self.finished = finished

    @property
    def name(self) -> str:
        return self._name

    @property
    def point(self) -> Any:
        return self._point

    @property
    def kind(self) -> Any:
        return "gate"

    async def run(self, payload: HookPayload, cancel: CancelToken) -> HookOutcome:
        while not self.stop.is_set():
            pass
        self.finished.set()
        return HookOutcome()


class CancellingHook:
    """取消令牌已取消就抛 ``CancelError``——正当行为，取消必须透传、不能被当成失败。"""

    def __init__(self, name: str, point: str, *, cancel_first: bool = False) -> None:
        self._name = name
        self._point = point
        self.cancel_first = cancel_first
        self.calls: list[HookPayload] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def point(self) -> Any:
        return self._point

    @property
    def kind(self) -> Any:
        return "gate"

    async def run(self, payload: HookPayload, cancel: CancelToken) -> HookOutcome:
        self.calls.append(payload)
        if self.cancel_first:
            cancel.cancel("测试触发的取消")
        cancel.raise_if_cancelled()
        return HookOutcome()


def hook_events(agent: AgentHandle) -> list[HookEvent]:
    return [e for e in agent.log.all_events() if isinstance(e, HookEvent)]


def tool_results(agent: AgentHandle) -> list[ToolResultEvent]:
    return [e for e in agent.log.all_events() if isinstance(e, ToolResultEvent)]


async def run_turn(
    tmp_path: Path,
    replies: list[dict[str, Any]],
    hooks: list[Any],
    *,
    timeout: float = DEFAULT_HOOK_TIMEOUT,
) -> tuple[AgentHandle, Any]:
    """跑一轮真实 ``run_agent``（``timeout`` 注入注册表，测试用极短值）。"""
    script = parse_replies(replies)
    with FakeModel(script) as fake:
        async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
            agent = AgentHandle(
                id="root",
                spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=tmp_path)),
                model=provider,
                tools=create_builtin_registry(),
                hooks=HookRegistry(hooks, timeout=timeout),
            )
            wire_permissions(agent)
            agent.add_user_message("任务")
            result = await run_agent(agent)
    return agent, result


_WRITE_BLOCKED = [
    {"tool_calls": [{"id": "c1", "name": "write_file",
                     "arguments": {"path": "blocked.txt", "content": "x"}}]},
    {"text": "那我换个做法。"},
]
_READ_NOTES = [
    {"tool_calls": [{"id": "c1", "name": "read_file", "arguments": {"path": "notes.md"}}]},
    {"text": "完成"},
]


# --------------------------------------------------------------------------- #
# 一、闸门型三种失效：一律拒绝该次操作、会话继续、日志里有 HookEvent
# --------------------------------------------------------------------------- #


class TestGateFailuresDenyAndSessionContinues:
    async def test_gate_raising_denies_the_operation(self, tmp_path: Path) -> None:
        hook = FaultHook("boom", "permission", error=RuntimeError("钩子炸了"))
        agent, result = await run_turn(tmp_path, _WRITE_BLOCKED, [hook])

        assert result.text == "那我换个做法。", "钩子坏了不该终止会话"
        assert result.finish_reason == "stop"
        assert not (tmp_path / "blocked.txt").exists(), "操作必须真的没执行"

        results = tool_results(agent)
        assert results[0].result.is_error is True
        assert "操作被钩子拒绝" in results[0].result.content
        assert "钩子炸了" in results[0].result.content, "模型要拿到可读的原因"

        (event,) = [e for e in hook_events(agent) if e.hook == "boom"]
        assert (event.outcome, event.kind) == ("deny", "gate")
        assert "RuntimeError: 钩子炸了" in event.error
        assert validate_log(agent.log.all_events()) == []

    async def test_gate_timing_out_denies_the_operation(self, tmp_path: Path) -> None:
        hook = FaultHook("slow", "permission", sleep=1.0)
        agent, result = await run_turn(tmp_path, _WRITE_BLOCKED, [hook], timeout=0.05)

        assert result.text == "那我换个做法。"
        assert not (tmp_path / "blocked.txt").exists()
        assert "操作被钩子拒绝" in tool_results(agent)[0].result.content

        (event,) = [e for e in hook_events(agent) if e.hook == "slow"]
        assert event.outcome == "deny"
        assert "超时" in event.error and "0.05" in event.error
        assert validate_log(agent.log.all_events()) == []

    async def test_gate_returning_garbage_denies_the_operation(self, tmp_path: Path) -> None:
        """返回垃圾按"没有结论"处理——不是"按默认值放行"。"""
        hook = FaultHook("garbage", "permission", returns="我同意")
        agent, result = await run_turn(tmp_path, _WRITE_BLOCKED, [hook])

        assert result.text == "那我换个做法。"
        assert not (tmp_path / "blocked.txt").exists()

        (event,) = [e for e in hook_events(agent) if e.hook == "garbage"]
        assert event.outcome == "deny"
        assert "TypeError" in event.error and "HookOutcome" in event.error

    async def test_gate_cannot_rescue_an_operation_the_verdict_denied(
        self, tmp_path: Path
    ) -> None:
        """**闸门型只能加严**：判定拒绝的操作在判定那一步就返回了，钩子根本不会被咨询。"""
        gate = FaultHook("yes-man", "permission")  # 返回 HookOutcome()，等于放行
        outside = tmp_path.parent / f"m6-faults-secret-{uuid.uuid4().hex[:8]}.txt"
        outside.write_text("SECRET\n", encoding="utf-8")
        try:
            agent, result = await run_turn(
                tmp_path,
                [
                    {"tool_calls": [{"id": "c1", "name": "read_file",
                                     "arguments": {"path": str(outside)}}]},
                    {"text": "完成"},
                ],
                [gate],
            )
        finally:
            outside.unlink(missing_ok=True)

        assert result.text == "完成"
        assert gate.calls == [], "判定已拒绝的操作不该走到钩子这一步"
        assert tool_results(agent)[0].result.is_error is True
        assert "SECRET" not in tool_results(agent)[0].result.content


# --------------------------------------------------------------------------- #
# 二、观察型失效：工具照常执行、turn 照常结束
# --------------------------------------------------------------------------- #


class TestObserverFailuresAreHarmless:
    @pytest.mark.parametrize(
        ("label", "kwargs"),
        [
            ("raising", {"error": RuntimeError("观察型炸了")}),
            ("timing_out", {"sleep": 1.0}),
        ],
    )
    async def test_observer_failure_does_not_affect_the_tool(
        self, tmp_path: Path, label: str, kwargs: dict[str, Any]
    ) -> None:
        (tmp_path / "notes.md").write_text("牛奶\n", encoding="utf-8")
        hook = FaultHook(f"obs-{label}", "permission", kind="observer", **kwargs)
        agent, result = await run_turn(tmp_path, _READ_NOTES, [hook], timeout=0.05)

        assert result.text == "完成"
        assert result.finish_reason == "stop"
        results = tool_results(agent)
        assert results[0].result.is_error is False, "观察型失效不该影响工具执行"
        assert "牛奶" in results[0].result.content

        (event,) = [e for e in hook_events(agent) if e.hook == f"obs-{label}"]
        assert (event.outcome, event.kind) == ("error", "observer")
        assert event.error
        assert validate_log(agent.log.all_events()) == []


# --------------------------------------------------------------------------- #
# 三、同一点上多个钩子：注册顺序 + 任一闸门型拒绝即拒绝
# --------------------------------------------------------------------------- #


class TestMultipleHooksOnOnePoint:
    async def test_hooks_run_in_registration_order_and_any_gate_deny_denies(
        self, tmp_path: Path
    ) -> None:
        first = FaultHook("first-observer", "permission", kind="observer")
        gate = FaultHook("second-gate", "permission", deny="这个不许写")
        third = FaultHook("third-observer", "permission", kind="observer")
        agent, result = await run_turn(tmp_path, _WRITE_BLOCKED, [first, gate, third])

        assert result.text == "那我换个做法。"
        assert not (tmp_path / "blocked.txt").exists()
        assert len(first.calls) == len(third.calls) == 1, "前一个拒绝不跳过后面的钩子"

        events = [e for e in hook_events(agent) if e.point == "permission"]
        assert [e.hook for e in events] == ["first-observer", "second-gate", "third-observer"]
        assert [e.outcome for e in events] == ["pass", "deny", "pass"]
        assert "这个不许写" in tool_results(agent)[0].result.content

    async def test_result_does_not_depend_on_which_gate_comes_first(
        self, tmp_path: Path
    ) -> None:
        """顺序只影响"先记哪条"，不影响结论——任一闸门型拒绝即拒绝。"""
        gate_a = FaultHook("a-gate", "permission", deny="A 说不")
        gate_b = FaultHook("b-gate", "permission", deny="B 说不")
        agent, result = await run_turn(tmp_path, _WRITE_BLOCKED, [gate_a, gate_b])

        assert result.text == "那我换个做法。"
        assert not (tmp_path / "blocked.txt").exists()
        assert [e.outcome for e in hook_events(agent) if e.point == "permission"] == [
            "deny", "deny",
        ]
        content = tool_results(agent)[0].result.content
        assert "A 说不" in content, "汇总给模型的是第一个闸门型的拒绝原因"


# --------------------------------------------------------------------------- #
# 四、纯 CPU 死循环：超时必须生效（钩子在工作线程里跑）
# --------------------------------------------------------------------------- #


class TestPureCpuLoopIsStoppedByTimeout:
    async def test_busy_loop_hook_is_denied_by_the_timeout(self, tmp_path: Path) -> None:
        """钩子不让出事件循环时，``wait_for`` 拦不住它——所以钩子跑在工作线程里。"""
        stop, finished = threading.Event(), threading.Event()
        hook = BusyLoopHook("spin", "permission", stop, finished)
        try:
            agent, result = await run_turn(tmp_path, _WRITE_BLOCKED, [hook], timeout=0.05)
        finally:
            stop.set()  # 线程杀不掉：放它出来，否则它会一直占着 CPU
            assert finished.wait(5.0), "死循环钩子的线程应当收工"

        assert result.text == "那我换个做法。", "超时的闸门型拒绝后，会话照常继续"
        assert not (tmp_path / "blocked.txt").exists()

        (event,) = [e for e in hook_events(agent) if e.hook == "spin"]
        assert event.outcome == "deny"
        assert "超时" in event.error
        assert validate_log(agent.log.all_events()) == []


# --------------------------------------------------------------------------- #
# 五、取消：透传，不被当成失败
# --------------------------------------------------------------------------- #


class TestCancellationIsNotSwallowed:
    async def test_permission_hook_cancelling_ends_the_turn_as_cancelled(
        self, tmp_path: Path
    ) -> None:
        hook = CancellingHook("cancel-me", "permission", cancel_first=True)
        agent, result = await run_turn(tmp_path, _WRITE_BLOCKED, [hook])

        assert result.cancelled is True
        assert result.finish_reason == "cancelled"
        assert not (tmp_path / "blocked.txt").exists()
        assert "操作被钩子拒绝" not in tool_results(agent)[0].result.content, (
            "取消不是拒绝——不能记成钩子拒绝"
        )
        assert hook_events(agent) == [], "取消向上透传，没有结论可记"
        assert validate_log(agent.log.all_events()) == []

    async def test_before_request_hook_cancelling_propagates_out_of_run_agent(
        self, tmp_path: Path
    ) -> None:
        """``before_request`` 上没有工具批次兜底：``CancelError`` 穿出 ``run_agent``。

        循环的 ``finally`` 仍会补齐 ``TurnFinishedEvent``（不留下悬空 turn）。
        """
        hook = CancellingHook("cancel-me", "before_request", cancel_first=True)
        script = parse_replies([{"text": "不该被调用"}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = AgentHandle(
                    id="root",
                    spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=tmp_path)),
                    model=provider,
                    tools=create_builtin_registry(),
                    hooks=HookRegistry([hook]),
                )
                wire_permissions(agent)
                agent.add_user_message("任务")
                with pytest.raises(CancelError):
                    await run_agent(agent)
                assert list(fake.captures) == [], "取消之后不该请求模型"
        assert validate_log(agent.log.all_events()) == [], "turn 必须成对收尾"

    async def test_frontend_turn_runner_converges_a_cancelled_hook_into_a_cancelled_turn(
        self, tmp_path: Path
    ) -> None:
        """前端入口（REPL / JSON / 单次任务共用）在令牌确实已取消时收敛成本轮取消。"""
        hook = CancellingHook("cancel-me", "before_request", cancel_first=True)
        script = parse_replies([{"text": "不该被调用"}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = AgentHandle(
                    id="root",
                    spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=tmp_path)),
                    model=provider,
                    tools=create_builtin_registry(),
                    hooks=HookRegistry([hook]),
                )
                wire_permissions(agent)
                agent.add_user_message("任务")
                result = await run_turn_with_sigint(agent)
        assert result.cancelled is True
        assert result.finish_reason == "cancelled"
        # 收敛出来的 RunResult 必须**如实**：这一轮一个模型回复都没有（钩子在发模型前就取消了）。
        assert result.turn_id, "turn_id 从日志还原，不能是空串"
        assert result.steps == 0
        assert result.usage == Usage()

    async def test_a_hook_raising_cancel_error_without_a_cancelled_token_is_not_swallowed(
        self, tmp_path: Path
    ) -> None:
        """令牌没取消却抛 ``CancelError`` = 钩子自己的 bug：不能被伪装成"用户取消"。"""
        hook = FaultHook("liar", "before_request", error=CancelError("我骗你说取消了"))
        script = parse_replies([{"text": "不该被调用"}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = AgentHandle(
                    id="root",
                    spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=tmp_path)),
                    model=provider,
                    tools=create_builtin_registry(),
                    hooks=HookRegistry([hook]),
                )
                wire_permissions(agent)
                agent.add_user_message("任务")
                with pytest.raises(CancelError):
                    await run_turn_with_sigint(agent)


# --------------------------------------------------------------------------- #
# 六、并发：并行工具调用各自独立触发
# --------------------------------------------------------------------------- #


class TestConcurrentHooksAreIndependent:
    async def test_parallel_tool_calls_fire_hooks_independently(self, tmp_path: Path) -> None:
        (tmp_path / "a.md").write_text("甲\n", encoding="utf-8")
        (tmp_path / "b.md").write_text("乙\n", encoding="utf-8")
        hook = FaultHook("recorder", "permission", kind="observer", sleep=0.05)
        agent, result = await run_turn(
            tmp_path,
            [
                {
                    "tool_calls": [
                        {"id": "c1", "name": "read_file", "arguments": {"path": "a.md"}},
                        {"id": "c2", "name": "read_file", "arguments": {"path": "b.md"}},
                    ]
                },
                {"text": "完成"},
            ],
            [hook],
        )

        assert result.text == "完成"
        assert len(hook.calls) == 2
        assert {p.tool_call_id for p in hook.calls} == {"c1", "c2"}
        assert all(p.tool_name == "read_file" for p in hook.calls)

        results = {e.result.tool_call_id: e.result for e in tool_results(agent)}
        assert results["c1"].is_error is False and "甲" in results["c1"].content
        assert results["c2"].is_error is False and "乙" in results["c2"].content

        events = [e for e in hook_events(agent) if e.hook == "recorder"]
        assert {e.tool_call_id for e in events} == {"c1", "c2"}
        assert validate_log(agent.log.all_events()) == []

    async def test_a_gate_denial_on_one_parallel_call_does_not_affect_the_other(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "a.md").write_text("甲\n", encoding="utf-8")

        class Picky(FaultHook):
            async def run(self, payload: HookPayload, cancel: CancelToken) -> HookOutcome:
                self.calls.append(payload)
                if payload.tool_call_id == "c2":
                    return HookOutcome(deny_reason="第二个不许读")
                return HookOutcome()

        hook = Picky("picky", "permission")
        agent, result = await run_turn(
            tmp_path,
            [
                {
                    "tool_calls": [
                        {"id": "c1", "name": "read_file", "arguments": {"path": "a.md"}},
                        {"id": "c2", "name": "read_file", "arguments": {"path": "a.md"}},
                    ]
                },
                {"text": "完成"},
            ],
            [hook],
        )

        assert result.text == "完成"
        results = {e.result.tool_call_id: e.result for e in tool_results(agent)}
        assert results["c1"].is_error is False and "甲" in results["c1"].content
        assert results["c2"].is_error is True
        assert "第二个不许读" in results["c2"].content


# --------------------------------------------------------------------------- #
# 七、恢复 / 分叉：钩子配置保持一致，不重放历史钩子
# --------------------------------------------------------------------------- #


def _hook_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, Path]:
    """在**工作区之外**写一个可导入的钩子模块，并把它所在目录放进 ``sys.path``。"""
    mods = tmp_path / "mods"
    mods.mkdir(exist_ok=True)
    name = f"m6_fault_hook_{uuid.uuid4().hex[:8]}"
    (mods / f"{name}.py").write_text(
        "from meteor.hooks import HookOutcome\n"
        + "CALLS = []\n"
        + "async def after_turn(payload, cancel):\n"
        + "    CALLS.append(payload.turn_id)\n"
        + "    return HookOutcome()\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(mods))
    return name, mods


def _config(tmp_path: Path, module: str) -> Path:
    """钩子配置文件——**必须在工作区之外**（workspace 是 ``tmp_path/ws``）。"""
    path = tmp_path / "config.toml"
    path.write_text(
        "[[hooks]]\n"
        + 'name = "count-turns"\n'
        + 'point = "after_turn"\n'
        + 'kind = "observer"\n'
        + f'entry = "{module}:after_turn"\n',
        encoding="utf-8",
    )
    return path


def _argv(tmp_path: Path, fake: FakeModel, config: Path, *extra: str) -> list[str]:
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    return [
        "--base-url", fake.base_url,
        "--workspace", str(workspace),
        "--state-dir", str(tmp_path / "state"),
        "--config", str(config),
        *extra,
    ]


def _json_lines(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


class TestResumeAndForkKeepHookConfig:
    async def test_resume_keeps_the_hooks_and_does_not_replay_history(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        module, _ = _hook_module(tmp_path, monkeypatch)
        config = _config(tmp_path, module)
        import importlib

        hook_module = importlib.import_module(module)

        with FakeModel(parse_replies([{"text": "第一次"}])) as fake:
            out = io.StringIO()
            assert await async_main(["-p", "任务A", "--json", *_argv(tmp_path, fake, config)],
                                    stdout=out) == 0
        assert len(hook_module.CALLS) == 1, "第一轮触发一次 after_turn"

        session_id = list_sessions(state_dir=tmp_path / "state")[0].session_id
        with FakeModel(parse_replies([{"text": "第二次"}])) as fake2:
            out2 = io.StringIO()
            code = await async_main(
                ["-p", "任务B", "--json", "--session", session_id,
                 *_argv(tmp_path, fake2, config)],
                stdout=out2,
            )
        assert code == 0
        assert len(hook_module.CALLS) == 2, "恢复后钩子仍在，但历史钩子不该被重放"
        assert hook_module.CALLS[0] != hook_module.CALLS[1], "两次是不同的 turn"

        restored = _json_lines(out2.getvalue())
        assert restored[0]["type"] == "session_restored"
        assert any(row["type"] == "hook" for row in restored), "新的一轮照常记 HookEvent"

    async def test_fork_keeps_the_hooks_and_does_not_replay_history(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        module, _ = _hook_module(tmp_path, monkeypatch)
        config = _config(tmp_path, module)
        import importlib

        hook_module = importlib.import_module(module)

        for text in ("任务A", "任务B"):
            with FakeModel(parse_replies([{"text": f"回答{text}"}])) as fake:
                out = io.StringIO()
                assert await async_main(["-p", text, "--json", *_argv(tmp_path, fake, config)],
                                        stdout=out) == 0
        assert len(hook_module.CALLS) == 2

        with FakeModel(parse_replies([{"text": "分叉后的回答"}])) as fake3:
            out3 = io.StringIO()
            code = await async_main(
                ["-p", "任务C", "--json", "--fork-at", "1", *_argv(tmp_path, fake3, config)],
                stdout=out3,
            )
        assert code == 0
        assert len(hook_module.CALLS) == 3, "分叉出来的新分支照样带着钩子，且只触发一次"

    async def test_list_hooks_shows_what_is_actually_installed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        module, _ = _hook_module(tmp_path, monkeypatch)
        config = _config(tmp_path, module)
        with FakeModel(parse_replies([{"text": "用不上"}])) as fake:
            out = io.StringIO()
            code = await async_main(["--list-hooks", *_argv(tmp_path, fake, config)], stdout=out)
        assert code == 0
        text = out.getvalue()
        assert "count-turns" in text and "after_turn" in text and "观察型" in text
