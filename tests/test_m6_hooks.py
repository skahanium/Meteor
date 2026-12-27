"""M6-6 hooks 契约与三个钩子点。

验收重点（照 M6-6 施工单）：

* 三个钩子点在**真实 ``run_agent``** 里各触发一次——不是只测 ``HookRegistry``；
* 闸门型钩子拒绝时：操作不执行、模型拿到可读说明、会话继续、日志里有 ``HookEvent``；
* **闸门型无法放宽**：钩子返回"放行"也救不回已被判定拒绝的操作（它根本不会被咨询）；
* 观察型钩子抛异常不影响这一次工具执行与这一轮结束；
* 钩子失效的三种形态（抛异常 / 超时 / 返回垃圾）各一格：闸门型 → 拒绝，观察型 → 只记日志；
* 钩子决策**不进上下文投影**，只进日志事件。

本文件不需要沙箱，任何平台都能跑。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from meteor.agent import AgentHandle, run_agent
from meteor.app.permissions import wire_permissions
from meteor.cancel import CancelError, CancelToken
from meteor.context import validate_log
from meteor.context.assembler import DefaultContextAssembler
from meteor.hooks import (
    DEFAULT_HOOK_TIMEOUT,
    HookOutcome,
    HookRegistry,
    fire_and_record,
)
from meteor.model import ChatCompletionsProvider
from meteor.permission.approval import ApprovalRequest, ApprovalResponse
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies
from meteor.tools import create_builtin_registry
from meteor.types import (
    AgentSpec,
    Boundary,
    HarnessMessageEvent,
    HookEvent,
    HookPayload,
    SandboxMode,
    ToolResultEvent,
)


_UNSET = object()


class RecordingHook:
    """记录每次调用的钩子；可以配置成返回拒绝、抛异常、或睡过超时。"""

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


class ApproveAll:
    def __init__(self) -> None:
        self.requests: list[ApprovalRequest] = []

    async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
        self.requests.append(request)
        return ApprovalResponse(True, request.targets, "test")


def hook_events(agent: AgentHandle) -> list[HookEvent]:
    return [e for e in agent.log.all_events() if isinstance(e, HookEvent)]


async def run_turn(
    tmp_path: Path,
    replies: list[dict[str, Any]],
    hooks: list[Any],
    *,
    approver: Any | None = None,
    mode: SandboxMode | None = None,
) -> tuple[AgentHandle, Any, Any]:
    """跑一轮真实 ``run_agent``，返回 ``(agent, 结果, 假模型)``。"""
    script = parse_replies(replies)
    with FakeModel(script) as fake:
        async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
            boundary = Boundary(workspace=tmp_path)
            agent = AgentHandle(
                id="root",
                spec=AgentSpec(name="root", model="m", boundary=boundary),
                model=provider,
                tools=create_builtin_registry(),
                hooks=HookRegistry(hooks),
            )
            wire_permissions(agent, mode=mode, approver=approver)
            agent.add_user_message("任务")
            result = await run_agent(agent)
    return agent, result, fake


# --------------------------------------------------------------------------- #
# 一、注册表：三条纪律在构造期就守住
# --------------------------------------------------------------------------- #


class TestRegistryValidation:
    def test_gate_cannot_register_on_a_point_with_nothing_to_deny(self) -> None:
        """``after_turn`` 上没有可拒绝的操作——闸门型注册进去只会"看起来在保护"。"""
        with pytest.raises(ValueError, match="没有可拒绝的操作"):
            HookRegistry([RecordingHook("g", "after_turn", kind="gate")])

    def test_observer_can_register_everywhere(self) -> None:
        registry = HookRegistry([RecordingHook("o", "after_turn", kind="observer")])
        assert registry.names() == ("o",)

    def test_duplicate_name_on_the_same_point_is_rejected(self) -> None:
        registry = HookRegistry([RecordingHook("h", "permission")])
        with pytest.raises(ValueError, match="已注册"):
            registry.register(RecordingHook("h", "permission"))

    def test_same_name_on_different_points_is_fine(self) -> None:
        registry = HookRegistry([
            RecordingHook("h", "before_request"),
            RecordingHook("h", "after_turn", kind="observer"),
        ])
        assert registry.names("before_request") == ("h",)
        assert registry.names("after_turn") == ("h",)

    def test_empty_name_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="不能为空"):
            HookRegistry([RecordingHook("  ", "permission")])

    def test_unknown_point_is_rejected(self) -> None:
        """写错点名的钩子**永远不会触发**——闸门型尤其危险：它看起来在保护。"""
        with pytest.raises(ValueError, match="point='somewhere_else' 未知"):
            HookRegistry([RecordingHook("g", "somewhere_else")])

    def test_illegal_kind_is_rejected(self) -> None:
        """失效语义按 ``kind`` 决定，写错会被静默当成观察型——注册时就报错。"""
        with pytest.raises(ValueError, match="kind='boss' 非法"):
            HookRegistry([RecordingHook("g", "permission", kind="boss")])

    def test_names_filters_by_point_in_registration_order(self) -> None:
        registry = HookRegistry([
            RecordingHook("b", "permission"),
            RecordingHook("a", "permission"),
            RecordingHook("c", "before_request", kind="observer"),
        ])
        assert registry.names("permission") == ("b", "a")
        assert registry.names() == ("b", "a", "c")
        assert len(registry) == 3


# --------------------------------------------------------------------------- #
# 二、失效语义：闸门型失效即拒绝，观察型失效只记日志
# --------------------------------------------------------------------------- #


class TestFailureSemantics:
    async def _fire(self, hook: Any, *, timeout: float = DEFAULT_HOOK_TIMEOUT) -> Any:
        registry = HookRegistry([hook], timeout=timeout)
        return await registry.fire(
            hook.point, HookPayload(agent_id="root", point=hook.point), CancelToken()
        )

    async def test_gate_denies(self) -> None:
        (result,) = await self._fire(RecordingHook("g", "permission", deny="不许"))
        assert (result.outcome, result.reason, result.error) == ("deny", "不许", "")

    async def test_gate_passing(self) -> None:
        (result,) = await self._fire(RecordingHook("g", "permission"))
        assert result.outcome == "pass"

    async def test_observer_has_no_deny_capability(self) -> None:
        """观察型即便返回 deny_reason 也不拒绝——如实记成 pass 并写明被忽略。"""
        (result,) = await self._fire(RecordingHook("o", "permission", kind="observer", deny="想拒"))
        assert result.outcome == "pass"
        assert "无拒绝能力" in result.reason

    @pytest.mark.parametrize("bad", [None, "deny", {"deny_reason": "x"}, True])
    async def test_gate_returning_garbage_is_treated_as_failure(self, bad: Any) -> None:
        """返回垃圾按"没有结论"处理——不是"按默认值放行"。"""
        (result,) = await self._fire(RecordingHook("g", "permission", returns=bad))
        assert result.outcome == "deny"
        assert "TypeError" in result.error and "HookOutcome" in result.error

    async def test_observer_returning_garbage_only_logs(self) -> None:
        (result,) = await self._fire(
            RecordingHook("o", "before_request", kind="observer", returns="ok")
        )
        assert result.outcome == "error"
        assert "TypeError" in result.error

    async def test_gate_raising_denies(self) -> None:
        (result,) = await self._fire(RecordingHook("g", "permission", error=RuntimeError("炸了")))
        assert result.outcome == "deny"
        assert "RuntimeError: 炸了" in result.error
        assert "按拒绝处理" in result.reason

    async def test_observer_raising_only_logs(self) -> None:
        (result,) = await self._fire(
            RecordingHook("o", "permission", kind="observer", error=RuntimeError("炸了"))
        )
        assert result.outcome == "error"
        assert "RuntimeError: 炸了" in result.error

    async def test_gate_timing_out_denies(self) -> None:
        (result,) = await self._fire(
            RecordingHook("g", "permission", sleep=1.0), timeout=0.05
        )
        assert result.outcome == "deny"
        assert "超时" in result.error

    async def test_observer_timing_out_only_logs(self) -> None:
        (result,) = await self._fire(
            RecordingHook("o", "after_turn", kind="observer", sleep=1.0), timeout=0.05
        )
        assert result.outcome == "error"
        assert "超时" in result.error

    async def test_cancellation_propagates_through_hooks(self) -> None:
        """协作取消不能被钩子吞掉——Ctrl-C 必须照常传到循环。"""
        with pytest.raises(CancelError):
            await self._fire(RecordingHook("g", "permission", error=CancelError("用户取消")))

    async def test_all_hooks_on_a_point_run_even_after_a_deny(self) -> None:
        """前一个拒绝不跳过后面的——多记一条结论比少记一条有用。"""
        second = RecordingHook("o", "permission", kind="observer")
        registry = HookRegistry([RecordingHook("g", "permission", deny="停"), second])
        results = await registry.fire(
            "permission", HookPayload(agent_id="root", point="permission"), CancelToken()
        )
        assert [r.outcome for r in results] == ["deny", "pass"]
        assert len(second.calls) == 1

    async def test_fire_and_record_returns_first_gate_deny_and_records_events(self) -> None:
        recorded: list[Any] = []
        registry = HookRegistry([
            RecordingHook("g", "permission", deny="第一个原因"),
            RecordingHook("g2", "permission", deny="第二个原因"),
            RecordingHook("o", "permission", kind="observer"),
        ])
        deny = await fire_and_record(
            registry, recorded.append, agent_id="root", parent_id=None,
            point="permission", cancel=CancelToken(), tool_call_id="c1",
            payload=HookPayload(agent_id="root", point="permission"),
        )
        assert deny == "第一个原因"
        assert [type(e).__name__ for e in recorded] == ["HookEvent"] * 3
        assert recorded[0].outcome == "deny" and recorded[0].tool_call_id == "c1"
        assert recorded[2].outcome == "pass" and recorded[2].kind == "observer"

    async def test_fire_and_record_with_no_registry_is_a_no_op(self) -> None:
        assert await fire_and_record(
            None, None, agent_id="root", parent_id=None,
            point="before_request", cancel=CancelToken(),
            payload=HookPayload(agent_id="root", point="before_request"),
        ) is None

    async def test_fire_and_record_without_a_recorder_still_denies(self) -> None:
        registry = HookRegistry([RecordingHook("g", "before_request", deny="停")])
        assert await fire_and_record(
            registry, None, agent_id="root", parent_id=None,
            point="before_request", cancel=CancelToken(),
            payload=HookPayload(agent_id="root", point="before_request"),
        ) == "停"


# --------------------------------------------------------------------------- #
# 三、三个点在真实 run_agent 里各触发一次
# --------------------------------------------------------------------------- #


class TestThreePointsFireInRealRun:
    async def test_each_point_fires_with_the_right_payload(self, tmp_path: Path) -> None:
        (tmp_path / "notes.md").write_text("牛奶\n", encoding="utf-8")
        before = RecordingHook("b", "before_request", kind="observer")
        permission = RecordingHook("p", "permission", kind="observer")
        after = RecordingHook("a", "after_turn", kind="observer")

        agent, result, _ = await run_turn(
            tmp_path,
            [
                {"tool_calls": [{"id": "c1", "name": "read_file",
                                 "arguments": {"path": "notes.md"}}]},
                {"text": "完成"},
            ],
            [before, permission, after],
        )

        assert result.text == "完成"
        # before_request 是**每个模型请求**一次（这一轮有两步：工具调用 → 收尾文本）；
        # permission 是每次工具调用一次；after_turn 是每轮一次。
        assert len(before.calls) == 2
        assert [p.step for p in before.calls] == [1, 2]
        assert len(permission.calls) == 1
        assert len(after.calls) == 1

        assert before.calls[0].point == "before_request"
        assert before.calls[0].turn_id == result.turn_id
        assert before.calls[0].agent_id == "root"

        perm = permission.calls[0]
        assert perm.tool_call_id == "c1"
        assert perm.tool_name == "read_file"
        assert perm.action == "read"
        assert perm.approved is False
        assert perm.command is None, "read_file 没有 command 参数"

        assert after.calls[0].finish_reason == "stop"
        assert after.calls[0].steps == 2, "steps 是这一轮的模型请求数（与 RunResult.steps 同义）"

        events = hook_events(agent)
        assert [(e.hook, e.point) for e in events] == [
            ("b", "before_request"), ("p", "permission"), ("b", "before_request"),
            ("a", "after_turn"),
        ]
        assert all(e.outcome == "pass" for e in events)
        assert validate_log(agent.log.all_events()) == []

    async def test_permission_payload_carries_the_bash_command_text(self, tmp_path: Path) -> None:
        """闸门型要判断"这条命令该不该跑"，就必须看得到完整命令。"""
        hook = RecordingHook("p", "permission", kind="observer")
        _, result, _ = await run_turn(
            tmp_path,
            [
                {"tool_calls": [{"id": "c1", "name": "bash",
                                 "arguments": {"command": "echo hello"}}]},
                {"text": "完成"},
            ],
            [hook],
        )
        assert result.text == "完成"
        assert hook.calls[0].command == "echo hello"
        assert hook.calls[0].action == "exec"

    async def test_permission_payload_marks_human_approval(self, tmp_path: Path) -> None:
        """ask 获批后 ``approved=True`` 且 ``targets`` 是人批准的具体值。"""
        outside = tmp_path.parent / "m6-hooks-outside.txt"
        outside.write_text("外面\n", encoding="utf-8")
        hook = RecordingHook("p", "permission", kind="observer")
        approver = ApproveAll()
        try:
            _, result, _ = await run_turn(
                tmp_path,
                [
                    {"tool_calls": [{"id": "c1", "name": "read_file",
                                     "arguments": {"path": str(outside)}}]},
                    {"text": "完成"},
                ],
                [hook],
                approver=approver,
            )
        finally:
            outside.unlink(missing_ok=True)
        assert result.text == "完成"
        assert approver.requests, "越界读取应当先问人"
        assert hook.calls[0].approved is True
        assert hook.calls[0].targets == (str(outside.resolve()),)

    async def test_hook_decisions_do_not_enter_the_context_projection(
        self, tmp_path: Path
    ) -> None:
        """钩子只进日志事件，不进模型上下文——否则恢复 / 分叉会重放钩子的决策。"""
        observer = RecordingHook("secret-observer", "before_request", kind="observer")
        agent, _, _ = await run_turn(tmp_path, [{"text": "好"}], [observer])

        request = DefaultContextAssembler().assemble(
            agent.log, agent.id, agent.spec, agent.tools.specs()
        )
        assert "secret-observer" not in str(request.messages)

    async def test_no_hooks_still_runs(self, tmp_path: Path) -> None:
        """默认句柄带一张空表——没有钩子时行为与 M6 之前完全一致。"""
        script = parse_replies([{"text": "好"}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = AgentHandle(
                    id="root",
                    spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=tmp_path)),
                    model=provider, tools=create_builtin_registry(),
                )
                wire_permissions(agent)
                agent.add_user_message("任务")
                result = await run_agent(agent)
        assert result.text == "好"
        assert hook_events(agent) == []


# --------------------------------------------------------------------------- #
# 四、闸门型拒绝：操作不执行、模型拿到可读说明、会话继续
# --------------------------------------------------------------------------- #


class TestGateDenial:
    async def test_permission_gate_stops_the_tool_and_the_session_continues(
        self, tmp_path: Path
    ) -> None:
        gate = RecordingHook("no-write", "permission", deny="这个文件不许改")
        agent, result, _ = await run_turn(
            tmp_path,
            [
                {"tool_calls": [{"id": "c1", "name": "write_file",
                                 "arguments": {"path": "blocked.txt", "content": "x"}}]},
                {"text": "那我换个做法。"},
            ],
            [gate],
        )

        assert result.text == "那我换个做法。", "被钩子拒绝不该终止会话"
        assert result.finish_reason == "stop"
        assert not (tmp_path / "blocked.txt").exists(), "操作必须真的没执行"

        results = [e for e in agent.log.all_events() if isinstance(e, ToolResultEvent)]
        assert len(results) == 1
        assert results[0].result.is_error is True
        assert "操作被钩子拒绝" in results[0].result.content
        assert "这个文件不许改" in results[0].result.content

        events = hook_events(agent)
        denied = [e for e in events if e.outcome == "deny"]
        assert len(denied) == 1
        assert denied[0].hook == "no-write" and denied[0].reason == "这个文件不许改"
        assert denied[0].tool_call_id == "c1"
        assert validate_log(agent.log.all_events()) == []

    async def test_before_request_gate_skips_the_model_entirely(self, tmp_path: Path) -> None:
        """装配后拒绝：模型**一次都不该被调用**，但这一轮仍然正常收尾。"""
        gate = RecordingHook("no-request", "before_request", deny="本轮不许请求模型")
        after = RecordingHook("a", "after_turn", kind="observer")
        agent, result, fake = await run_turn(tmp_path, [{"text": "不该被调用"}], [gate, after])

        assert list(fake.captures) == [], "闸门型在 before_request 拒绝后不该请求模型"
        assert result.finish_reason == "hook_denied"
        assert result.text == ""
        assert len(after.calls) == 1, "被拒绝的这一轮也要收尾——after_turn 照常触发"
        assert after.calls[0].finish_reason == "hook_denied"

        notices = [e for e in agent.log.all_events() if isinstance(e, HarnessMessageEvent)]
        assert any("本轮不许请求模型" in e.message.text for e in notices), (
            "拒绝原因要作为 harness 消息留在日志里"
        )
        assert validate_log(agent.log.all_events()) == []

    async def test_gate_cannot_rescue_an_operation_the_verdict_denied(
        self, tmp_path: Path
    ) -> None:
        """**闸门型无法放宽**：判定拒绝的操作在判定那一步就返回了，钩子根本不会被咨询。

        这条用例里的闸门型钩子"同意一切"（返回放行）——但越界读取仍然被拒绝。
        """
        gate = RecordingHook("yes-man", "permission")  # 返回 HookOutcome()，等于放行
        outside = tmp_path.parent / "m6-hooks-secret.txt"
        outside.write_text("SECRET\n", encoding="utf-8")
        try:
            agent, result, _ = await run_turn(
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
        results = [e for e in agent.log.all_events() if isinstance(e, ToolResultEvent)]
        assert results[0].result.is_error is True
        assert "SECRET" not in results[0].result.content

    async def test_gate_cannot_rescue_when_the_user_declined(self, tmp_path: Path) -> None:
        """人拒绝了一次性批准——钩子同样救不回来。"""
        gate = RecordingHook("yes-man", "permission")
        outside = tmp_path.parent / "m6-hooks-secret2.txt"
        outside.write_text("SECRET\n", encoding="utf-8")

        class Decline:
            async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
                return ApprovalResponse(False, (), "test")

        try:
            agent, result, _ = await run_turn(
                tmp_path,
                [
                    {"tool_calls": [{"id": "c1", "name": "read_file",
                                     "arguments": {"path": str(outside)}}]},
                    {"text": "完成"},
                ],
                [gate],
                approver=Decline(),
            )
        finally:
            outside.unlink(missing_ok=True)

        assert result.text == "完成"
        assert gate.calls == []
        results = [e for e in agent.log.all_events() if isinstance(e, ToolResultEvent)]
        assert "用户拒绝" in results[0].result.content


# --------------------------------------------------------------------------- #
# 五、观察型失效不影响执行
# --------------------------------------------------------------------------- #


class TestObserverFailureIsHarmless:
    @pytest.mark.parametrize("point", ["before_request", "permission", "after_turn"])
    async def test_observer_raising_does_not_affect_the_turn(
        self, tmp_path: Path, point: str
    ) -> None:
        (tmp_path / "notes.md").write_text("牛奶\n", encoding="utf-8")
        broken = RecordingHook("boom", point, kind="observer", error=RuntimeError("观察型炸了"))
        agent, result, _ = await run_turn(
            tmp_path,
            [
                {"tool_calls": [{"id": "c1", "name": "read_file",
                                 "arguments": {"path": "notes.md"}}]},
                {"text": "完成"},
            ],
            [broken],
        )

        assert result.text == "完成"
        assert result.finish_reason == "stop"
        results = [e for e in agent.log.all_events() if isinstance(e, ToolResultEvent)]
        assert results[0].result.is_error is False, "观察型失效不该影响工具执行"
        assert "牛奶" in results[0].result.content

        events = [e for e in hook_events(agent) if e.hook == "boom"]
        # before_request 每个模型请求一次（两步），其余每轮 / 每次工具调用一次。
        assert len(events) == (2 if point == "before_request" else 1)
        assert all(e.outcome == "error" for e in events)
        assert events[0].outcome == "error"
        assert "观察型炸了" in events[0].error
        assert validate_log(agent.log.all_events()) == []


# --------------------------------------------------------------------------- #
# 六、事件编解码与"不进上下文"
# --------------------------------------------------------------------------- #


class TestHookEventCodec:
    def test_round_trip(self) -> None:
        from meteor.types import event_from_dict

        event = HookEvent(
            agent_id="root", point="permission", hook="g", kind="gate",
            outcome="deny", reason="不许", error="", duration_ms=7, tool_call_id="c1",
        )
        assert event_from_dict(event.to_dict()) == event

    def test_invalid_point_is_rejected_on_decode(self) -> None:
        from meteor.types import event_from_dict

        row = HookEvent(agent_id="root", point="permission", hook="g", kind="gate",
                        outcome="pass").to_dict()
        row["point"] = "somewhere_else"
        with pytest.raises(ValueError):
            event_from_dict(row)
