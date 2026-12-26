"""M5 故障注入全矩阵：每格一个独立用例（M5-11 收口，路线图"它能跑吗"）。

这个文件把 M5 的失效场景收成一张矩阵，确保**每一格都有人守**，并且尽量走
**真实产品路径**（CLI + 假模型 + 落盘会话），而不是只测包装器的内部函数——
M4 审查的教训是"单测全绿、默认路径却没走通"。

矩阵（原 M5-11 收尾施工单定义的十格；阶段收口后以本文件为准）：

| 注入点 | 断言 |
|---|---|
| 重试耗尽（连续 5xx / 超时） | 抛出最后一个 ``ModelError``；尝试次数与 ``model_attempt`` 数一致 |
| 已产出 delta 后失败 | 不重试、直接抛（不出现重复文本） |
| 取消与重试竞争 | 不重试、不降级、``CancelError`` 透传为协作取消 |
| 降级全失败 | 尝试次数如实；``model_degraded`` 记录；不静默成功 |
| 预算超限（三种） | ``budget_exhausted`` 写入；``RunResult.text`` 保留；状态收尾正确 |
| 连续截断 | 达到阈值熔断；中间成功一次清零 |
| 快照写失败 | 拒绝写、目标不变、无半截快照 |
| undo 遇缺失快照 | 跳过并进 ``skipped``，不崩 |
| 恢复/分叉后配置漂移 | 预算/价目表/快照目录保持一致（回归） |
| 确定性守卫（元测试） | 预算/熔断/undo 决策不依赖时间（注入时间依赖 → 守卫变红） |
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import io
import json
from pathlib import Path
from typing import Any

import pytest

from meteor.agent import AgentHandle, run_agent
from meteor.app.cli import async_main
from meteor.app.model_wiring import build_model_stack
from meteor.app.session_wiring import fork_session, resume_session, start_new_session
from meteor.cancel import CancelToken
from meteor.config import load_config
from meteor.context import ForkPoint, read_events_readonly, validate_log
from meteor.model import ChatCompletionsProvider
from meteor.session import list_sessions
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies, parse_script
from meteor.tools import create_builtin_registry
from meteor.types import (
    AgentSpec,
    AgentCancelledEvent,
    AssistantMessageEvent,
    Budget,
    Boundary,
    Message,
    ModelAttemptEvent,
    ModelDegradedEvent,
    ModelRequest,
    SideEffectEvent,
    SnapshotEvent,
    ToolResultEvent,
    UndoEvent,
    Usage,
)

#: 连续截断熔断阈值（ADR-0019：拍的，待实测调整）。
TRUNCATION_THRESHOLD = 3


def _ws(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return ws


def _state(tmp_path: Path) -> Path:
    return tmp_path / "state"


def _argv(tmp_path: Path, fake: FakeModel, *extra: str) -> list[str]:
    return [
        "-p",
        "任务",
        "--json",
        "--base-url",
        fake.base_url,
        "--workspace",
        str(_ws(tmp_path)),
        "--state-dir",
        str(_state(tmp_path)),
        *extra,
    ]


def _json_lines(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _typed(events: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [event for event in events if event["type"] == kind]


def _usage(prompt: int, completion: int) -> dict[str, Any]:
    return {"prompt_tokens": prompt, "completion_tokens": completion}


async def _run_cli(
    tmp_path: Path, script: Any, *extra: str, stderr: io.StringIO | None = None
) -> tuple[int, list[dict[str, Any]], int]:
    """跑真实 CLI（JSON 模式），返回 ``(退出码, 事件列表, 假模型收到的请求数)``。"""
    out = io.StringIO()
    err = stderr if stderr is not None else io.StringIO()
    with FakeModel(script) as fake:
        code = await async_main(_argv(tmp_path, fake, *extra), stdout=out, stderr=err)
        captures = len(fake.captures)
    assert not err.getvalue(), f"stderr 不应有输出：{err.getvalue()}"
    return code, _json_lines(out.getvalue()), captures


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _pricing_config(tmp_path: Path) -> Path:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "\n".join(
            [
                "[pricing]",
                "input = 2.0",
                "cached = 0.5",
                "cache_creation = 2.5",
                "output = 8.0",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return cfg


# --------------------------------------------------------------------------- #
# 1. 重试耗尽
# --------------------------------------------------------------------------- #


class TestRetryExhausted:
    async def test_consecutive_5xx_raises_last_error_and_attempts_are_honest(
        self, tmp_path: Path
    ) -> None:
        script = parse_script(
            [
                {"type": "fault", "fault": "http_error", "status": 500},
                {"type": "fault", "fault": "http_error", "status": 502},
                {"type": "fault", "fault": "http_error", "status": 503},
                {"text": "不应到达"},
            ]
        )
        code, events, captures = await _run_cli(
            tmp_path, script, "--retry-max-attempts", "3", "--retry-base-delay", "0"
        )
        assert code == 1, "重试耗尽必须失败，不能静默成功"
        assert captures == 3, "请求数必须等于尝试次数"
        attempts = _typed(events, "model_attempt")
        assert [a["attempt"] for a in attempts] == [1, 2, 3]
        assert [a["max_attempts"] for a in attempts] == [3, 3, 3]
        assert [a["status_code"] for a in attempts] == [500, 502, 503]
        errors = _typed(events, "error")
        assert len(errors) == 1 and errors[0]["code"] == "ModelHTTPError"
        assert "503" in errors[0]["message"], "抛出的必须是最后一个错误"
        finished = _typed(events, "turn_finished")
        assert len(finished) == 1 and finished[0]["finish_reason"] == "error"
        log_events, warnings = read_events_readonly(
            list_sessions(state_dir=_state(tmp_path))[0].events_path
        )
        assert warnings == ()
        assert validate_log(log_events) == []

    async def test_consecutive_timeouts_exhaust_the_same_way(self, tmp_path: Path) -> None:
        script = parse_script(
            [
                {"type": "fault", "fault": "timeout", "seconds": 5},
                {"type": "fault", "fault": "timeout", "seconds": 5},
                {"text": "不应到达"},
            ]
        )
        code, events, captures = await _run_cli(
            tmp_path,
            script,
            "--retry-max-attempts",
            "2",
            "--retry-base-delay",
            "0",
            "--timeout",
            "0.05",
        )
        assert code == 1
        assert captures == 2
        attempts = _typed(events, "model_attempt")
        assert [a["attempt"] for a in attempts] == [1, 2]
        assert all(a["error_kind"] == "ModelTimeoutError" for a in attempts)
        assert all(a["status_code"] is None for a in attempts)
        assert _typed(events, "error")[0]["code"] == "ModelTimeoutError"


# --------------------------------------------------------------------------- #
# 2. 已产出 delta 后失败
# --------------------------------------------------------------------------- #


class TestEmittedDeltaThenFailure:
    async def test_stream_cut_after_text_is_not_retried(self, tmp_path: Path) -> None:
        script = parse_script(
            [
                {"type": "fault", "fault": "stream_cut"},
                {"text": "重试后的重复文本"},
            ]
        )
        code, events, captures = await _run_cli(
            tmp_path, script, "--retry-max-attempts", "3", "--retry-base-delay", "0"
        )
        assert code == 1
        assert captures == 1, "已产出 delta 后不得重试"
        deltas = _typed(events, "text_delta")
        assert len(deltas) == 1, "前端不能看到重复文本"
        assert "重试后的重复文本" not in json.dumps(events, ensure_ascii=False)
        attempts = _typed(events, "model_attempt")
        assert len(attempts) == 1
        assert attempts[0]["error_kind"] == "ModelStreamError"
        assert _typed(events, "turn_finished")[0]["finish_reason"] == "error"


# --------------------------------------------------------------------------- #
# 3. 取消与重试竞争
# --------------------------------------------------------------------------- #


class TestCancelRacesRetry:
    async def test_cancel_during_backoff_neither_retries_nor_falls_back(
        self, tmp_path: Path
    ) -> None:
        """退避等待期间按下取消：不发第二个请求、不降级、按协作取消收尾。"""
        ws = _ws(tmp_path)
        script = parse_script(
            [
                {"type": "fault", "fault": "http_error", "status": 500},
                {"text": "不应到达"},
            ]
        )
        with FakeModel(script) as fake:
            config = load_config(
                overrides={
                    "base_url": fake.base_url,
                    "workspace": str(ws),
                    "retry_max_attempts": 3,
                    "retry_base_delay": 30.0,  # 足够长，取消一定落在退避等待里
                    "fallback_models": ["backup-model"],
                },
                env={},
                config_path=None,
            )
            stack = build_model_stack(config)
            startup = start_new_session(
                model=config.model,
                workspace=ws,
                provider=stack.provider,
                tools=create_builtin_registry(),
                spec=AgentSpec(
                    name="root", model=config.model, boundary=Boundary(workspace=ws)
                ),
                state_dir=_state(tmp_path),
            )
            agent = startup.agent
            stack.bind_agent(agent)  # CLI 的 _startup_for 会做这一步：记账回调绑到当前句柄
            try:
                def on_event(event: Any) -> None:
                    if isinstance(event, ModelAttemptEvent) and event.error_kind:
                        agent.cancel.cancel("用户在退避期间取消")

                unsubscribe = agent.events.add_listener(on_event)
                agent.add_user_message("问")
                try:
                    result = await asyncio.wait_for(run_agent(agent), timeout=5.0)
                finally:
                    unsubscribe()
            finally:
                startup.close()
                await stack.aclose()
            captures = len(fake.captures)

        assert captures == 1, "取消后不得再发重试请求"
        assert result.cancelled is True
        assert result.finish_reason == "cancelled"
        events = list(agent.log.all_events())
        assert not any(isinstance(e, ModelDegradedEvent) for e in events), "取消不得降级"
        cancelled = [e for e in events if isinstance(e, AgentCancelledEvent)]
        assert len(cancelled) == 1
        assert cancelled[0].reason == "用户在退避期间取消"
        assert [a.attempt for a in events if isinstance(a, ModelAttemptEvent)] == [1]
        assert agent.status == "cancelled"
        assert agent.active_tool_calls == ()
        assert validate_log(events) == []


# --------------------------------------------------------------------------- #
# 4. 降级全失败
# --------------------------------------------------------------------------- #


class TestFallbackAllFail:
    async def test_every_target_fails_honestly_and_never_silently_succeeds(
        self, tmp_path: Path
    ) -> None:
        script = parse_script(
            [
                {"type": "fault", "fault": "http_error", "status": 500},
                {"type": "fault", "fault": "http_error", "status": 503},
                {"type": "fault", "fault": "http_error", "status": 500},
                {"type": "fault", "fault": "http_error", "status": 502},
                {"type": "fault", "fault": "http_error", "status": 504},
                {"type": "fault", "fault": "http_error", "status": 429},
                {"text": "不应到达"},
            ]
        )
        out = io.StringIO()
        with FakeModel(script) as fake:
            code = await async_main(
                _argv(
                    tmp_path,
                    fake,
                    "--retry-max-attempts",
                    "2",
                    "--retry-base-delay",
                    "0",
                    "--fallback-model",
                    "backup-a",
                    "--fallback-model",
                    "backup-b",
                ),
                stdout=out,
            )
            models = [capture.request["model"] for capture in fake.captures]
        assert code == 1
        assert models == [
            "deepseek-chat",
            "deepseek-chat",
            "backup-a",
            "backup-a",
            "backup-b",
            "backup-b",
        ], "每个目标各尝试 max_attempts 次，顺序如实"
        events = _json_lines(out.getvalue())
        attempts = _typed(events, "model_attempt")
        assert [a["attempt"] for a in attempts] == [1, 2, 1, 2, 1, 2]
        assert [a["model"] for a in attempts] == [
            "deepseek-chat",
            "deepseek-chat",
            "backup-a",
            "backup-a",
            "backup-b",
            "backup-b",
        ], "每次尝试都带实际请求的模型名：换模型后的第 1 次尝试不会与主模型的混淆"
        assert all(a["error_kind"] == "ModelHTTPError" for a in attempts)
        degraded = _typed(events, "model_degraded")
        assert [(d["from_model"], d["to_model"], d["attempts"]) for d in degraded] == [
            ("deepseek-chat", "backup-a", 2),
            ("backup-a", "backup-b", 2),
        ], "每次切换记一条 model_degraded，attempts 如实"
        errors = _typed(events, "error")
        assert len(errors) == 1 and errors[0]["code"] == "ModelHTTPError"
        assert "429" in errors[0]["message"], "抛出的是最后一个目标的最后一个错误"
        assert _typed(events, "turn_finished")[0]["finish_reason"] == "error"
        assert not _typed(events, "text_delta")


# --------------------------------------------------------------------------- #
# 5. 预算超限（三种）
# --------------------------------------------------------------------------- #


def _write_then_text_step(label: str, usage: dict[str, Any] | None = None) -> dict[str, Any]:
    step: dict[str, Any] = {
        "text": f"{label}：先写文件",
        "tool_calls": [
            {
                "id": "c1",
                "name": "write_file",
                "arguments": {"path": "should_not_exist.txt", "content": "x"},
            }
        ],
    }
    if usage is not None:
        step["usage"] = usage
    return step


class TestBudgetExhausted:
    async def _assert_tool_never_executed_and_log_clean(self, tmp_path: Path) -> None:
        assert not (_ws(tmp_path) / "should_not_exist.txt").exists(), "超限后待执行工具绝不执行"
        info = list_sessions(state_dir=_state(tmp_path))[0]
        events, warnings = read_events_readonly(info.events_path)
        assert warnings == ()
        assert validate_log(events) == [], "超限收尾必须零悬空 tool_call_id"
        results = [e for e in events if isinstance(e, ToolResultEvent)]
        assert [r.result.tool_call_id for r in results] == ["c1"]
        assert results[0].result.is_error is True
        assert "预算耗尽" in results[0].result.content
        assert not any(isinstance(e, (SideEffectEvent, SnapshotEvent)) for e in events)

    async def test_max_steps_finishes_the_step_then_stops_before_next_model_call(
        self, tmp_path: Path
    ) -> None:
        """``max_steps`` 数的是"步"：超限那一步的工具执行完，下一次模型调用前停下。"""
        script = parse_replies([_write_then_text_step("步数"), {"text": "不应到达"}])
        code, events, captures = await _run_cli(tmp_path, script, "--max-steps", "1")
        assert code == 0 and captures == 1, "用满步数后不得再发模型请求"
        exhausted = _typed(events, "budget_exhausted")
        assert len(exhausted) == 1
        assert (exhausted[0]["limit"], exhausted[0]["used"], exhausted[0]["limit_value"]) == (
            "max_steps",
            1,
            1,
        )
        finished = _typed(events, "turn_finished")
        assert len(finished) == 1 and finished[0]["finish_reason"] == "max_steps"
        assert (_ws(tmp_path) / "should_not_exist.txt").read_text(encoding="utf-8") == "x", (
            "这一步的工具属于本步，先执行完再停"
        )
        info = list_sessions(state_dir=_state(tmp_path))[0]
        log_events, warnings = read_events_readonly(info.events_path)
        assert warnings == ()
        assert validate_log(log_events) == []
        assert len([e for e in log_events if isinstance(e, SideEffectEvent)]) == 1

    async def test_run_result_text_is_preserved_on_budget_stop(self, tmp_path: Path) -> None:
        """``RunResult.text`` 保留本轮最后一条助手正文，运行态复位。"""
        script = parse_replies([_write_then_text_step("保留文本"), {"text": "不应到达"}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = AgentHandle(
                    id="root",
                    spec=AgentSpec(
                        name="root",
                        model="deepseek-chat",
                        boundary=Boundary(workspace=_ws(tmp_path)),
                        budget=Budget(max_steps=1),
                    ),
                    model=provider,
                    tools=create_builtin_registry(),
                )
                agent.add_user_message("问")
                result = await run_agent(agent)
        assert result.finish_reason == "max_steps"
        assert result.text == "保留文本：先写文件"
        assert result.cancelled is False
        assert agent.status == "completed"
        assert agent.active_tool_calls == ()
        assert validate_log(agent.log.all_events()) == []

    async def test_max_tokens_stops_in_the_same_step(self, tmp_path: Path) -> None:
        script = parse_replies(
            [_write_then_text_step("token", _usage(80, 30)), {"text": "不应到达"}]
        )
        code, events, captures = await _run_cli(tmp_path, script, "--max-tokens", "100")
        assert code == 0 and captures == 1, "单步跨过上限立即停止，不滞后到下一步"
        exhausted = _typed(events, "budget_exhausted")
        assert (exhausted[0]["limit"], exhausted[0]["used"], exhausted[0]["limit_value"]) == (
            "max_tokens",
            110,
            100,
        )
        assert _typed(events, "turn_finished")[0]["finish_reason"] == "max_tokens"
        await self._assert_tool_never_executed_and_log_clean(tmp_path)

    async def test_max_cost_uses_pricing_table(self, tmp_path: Path) -> None:
        cfg = _pricing_config(tmp_path)
        script = parse_replies(
            [_write_then_text_step("成本", _usage(1_000_000, 100_000)), {"text": "不应到达"}]
        )
        code, events, captures = await _run_cli(
            tmp_path, script, "--config", str(cfg), "--max-cost", "1.5"
        )
        assert code == 0 and captures == 1
        exhausted = _typed(events, "budget_exhausted")
        # 100 万输入 × 2 元 + 10 万输出 × 8 元 = 2.0 + 0.8 = 2.8 元 → 280 分
        assert (exhausted[0]["limit"], exhausted[0]["used"], exhausted[0]["limit_value"]) == (
            "max_cost",
            280,
            150,
        )
        assert _typed(events, "turn_finished")[0]["finish_reason"] == "max_cost"
        await self._assert_tool_never_executed_and_log_clean(tmp_path)


# --------------------------------------------------------------------------- #
# 6. 连续截断
# --------------------------------------------------------------------------- #


def _truncated(label: str) -> dict[str, Any]:
    """被截断的一步：带工具调用（整批拒执行并配对），循环继续下一步。"""
    return {
        "text": label,
        "finish_reason": "length",
        "tool_calls": [{"id": f"t-{label}", "name": "bash", "arguments": {"command": "echo x"}}],
    }


def _successful_step(label: str) -> dict[str, Any]:
    """成功的一步：带工具调用且未被截断（工具执行、连续截断计数清零）。"""
    return {
        "text": label,
        "tool_calls": [{"id": f"s-{label}", "name": "bash", "arguments": {"command": "echo ok"}}],
    }


class TestConsecutiveTruncation:
    async def test_three_in_a_row_trip_the_breaker(self, tmp_path: Path) -> None:
        assert TRUNCATION_THRESHOLD == 3
        script = parse_replies([_truncated("一"), _truncated("二"), _truncated("三"), {"text": "不应到达"}])
        code, events, captures = await _run_cli(tmp_path, script)
        assert code == 0
        assert captures == TRUNCATION_THRESHOLD
        exhausted = _typed(events, "budget_exhausted")
        assert (exhausted[0]["limit"], exhausted[0]["used"], exhausted[0]["limit_value"]) == (
            "consecutive_truncations",
            3,
            3,
        )
        assert _typed(events, "turn_finished")[0]["finish_reason"] == "consecutive_truncations"

    async def test_one_success_resets_the_counter(self, tmp_path: Path) -> None:
        script = parse_replies(
            [
                _truncated("一"),
                _successful_step("成功一次"),
                _truncated("二"),
                _truncated("三"),
                _truncated("四"),
                {"text": "不应到达"},
            ]
        )
        code, events, captures = await _run_cli(tmp_path, script)
        assert code == 0
        assert captures == 5, "中间成功清零：第 5 步才是重新累计的第 3 次"
        executed = [e for e in _typed(events, "tool_result") if not e["result"]["is_error"]]
        assert len(executed) == 1, "只有成功那一步的工具真的执行"
        exhausted = _typed(events, "budget_exhausted")
        assert len(exhausted) == 1
        assert exhausted[0]["used"] == 3
        assert _typed(events, "turn_finished")[0]["finish_reason"] == "consecutive_truncations"

    async def test_breaker_does_not_block_the_next_turn(self, tmp_path: Path) -> None:
        """新的一轮重新计数：熔断不会永久卡死会话。"""
        script = parse_replies(
            [_truncated("一"), _truncated("二"), _truncated("三"), {"text": "新轮正常回答"}]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = AgentHandle(
                    id="root",
                    spec=AgentSpec(
                        name="root",
                        model="deepseek-chat",
                        boundary=Boundary(workspace=_ws(tmp_path)),
                    ),
                    model=provider,
                    tools=create_builtin_registry(),
                )
                agent.add_user_message("第一问")
                first = await run_agent(agent)
                agent.add_user_message("第二问")
                second = await run_agent(agent)
        assert first.finish_reason == "consecutive_truncations"
        assert second.finish_reason == "stop"
        assert second.text == "新轮正常回答"


# --------------------------------------------------------------------------- #
# 7. 快照写失败
# --------------------------------------------------------------------------- #


class TestSnapshotWriteFailure:
    async def test_snapshot_failure_refuses_write_and_leaves_no_half_snapshot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import meteor.tools.snapshot as snapshot_module

        target = _ws(tmp_path) / "a.txt"
        target.write_text("ORIGINAL\n", encoding="utf-8")
        before = _digest(target)

        def fail_capture(self: Any, target: Path, tool_call_id: str) -> Any:
            raise snapshot_module.SnapshotError("磁盘只读，无法创建写前快照")

        monkeypatch.setattr(snapshot_module.SnapshotStore, "capture", fail_capture)
        script = parse_replies(
            [
                {
                    "tool_calls": [
                        {
                            "id": "c1",
                            "name": "write_file",
                            "arguments": {"path": "a.txt", "content": "NEW\n"},
                        }
                    ]
                },
                {"text": "写入被拒绝"},
            ]
        )
        code, events, _captures = await _run_cli(tmp_path, script)
        assert code == 0
        assert _digest(target) == before, "快照失败必须拒绝写，目标一个字节不变"
        results = _typed(events, "tool_result")
        assert len(results) == 1 and results[0]["result"]["is_error"] is True
        assert "写前快照" in results[0]["result"]["content"]
        assert not _typed(events, "snapshot")
        assert not _typed(events, "side_effect")
        info = list_sessions(state_dir=_state(tmp_path))[0]
        leftovers = sorted(p.name for p in info.snapshot_dir.iterdir())
        assert leftovers == [], "不能留下半截快照或清单"


# --------------------------------------------------------------------------- #
# 8. undo 遇缺失快照
# --------------------------------------------------------------------------- #


class TestUndoWithMissingSnapshot:
    async def test_missing_snapshot_files_are_skipped_not_crashing(self, tmp_path: Path) -> None:
        (_ws(tmp_path) / "keep.txt").write_text("old\n", encoding="utf-8")
        script = parse_replies(
            [
                {
                    "tool_calls": [
                        {"id": "c1", "name": "write_file", "arguments": {"path": "keep.txt", "content": "new\n"}}
                    ]
                },
                {"text": "写完了"},
            ]
        )
        code, events, _captures = await _run_cli(tmp_path, script)
        assert code == 0
        side_effects = _typed(events, "side_effect")
        assert len(side_effects) == 1 and side_effects[0]["reversible"] is True
        info = list_sessions(state_dir=_state(tmp_path))[0]
        for snapshot_file in info.snapshot_dir.glob("*.snap"):
            snapshot_file.unlink()  # 模拟快照被清理/手工删除

        out = io.StringIO()
        err = io.StringIO()
        undo_code = await async_main(
            [
                "--undo-last",
                "1",
                "--session",
                info.session_id,
                "--state-dir",
                str(_state(tmp_path)),
                "--workspace",
                str(_ws(tmp_path)),
            ],
            stdout=out,
            stderr=err,
        )
        assert undo_code == 0, err.getvalue()
        assert "快照缺失" in out.getvalue()
        assert (_ws(tmp_path) / "keep.txt").read_text(encoding="utf-8") == "new\n", (
            "缺失快照时不得乱还原"
        )
        log_events, warnings = read_events_readonly(info.events_path)
        assert warnings == ()
        assert validate_log(log_events) == []
        undo_events = [e for e in log_events if isinstance(e, UndoEvent)]
        assert len(undo_events) == 1
        assert undo_events[0].restored == ()
        assert undo_events[0].skipped == (side_effects[0]["seq"],)


# --------------------------------------------------------------------------- #
# 9. 恢复 / 分叉后配置漂移
# --------------------------------------------------------------------------- #


class TestResumeForkKeepConfiguration:
    async def test_budget_pricing_and_snapshot_dir_survive_resume_and_fork(
        self, tmp_path: Path
    ) -> None:
        cfg = _pricing_config(tmp_path)
        config = load_config(
            overrides={
                "workspace": str(_ws(tmp_path)),
                "max_tokens": 500,
                "max_cost": 3.0,
            },
            env={},
            config_path=cfg,
        )
        script = parse_replies([{"text": "第一轮"}])
        code, _events, _captures = await _run_cli(
            tmp_path,
            script,
            "--config",
            str(cfg),
            "--max-tokens",
            "500",
            "--max-cost",
            "3.0",
        )
        assert code == 0
        base = list_sessions(state_dir=_state(tmp_path))[0]
        expected_budget = Budget(
            max_steps=config.max_steps, max_tokens=500, max_cost=3.0
        )

        class _Null:
            def stream(self, request: ModelRequest, cancel: CancelToken) -> Any:
                raise AssertionError("恢复/分叉本身不应调用模型")

        restored = resume_session(
            base.session_id,
            provider=_Null(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
            state_dir=_state(tmp_path),
            max_tokens=500,
            max_cost=3.0,
            pricing=config.pricing,
        )
        try:
            assert restored.agent.spec.budget == expected_budget
            assert restored.agent.prices == config.pricing
            assert restored.agent.snapshot_store is not None
            assert restored.agent.snapshot_store.root == base.snapshot_dir
        finally:
            restored.close()

        forked = fork_session(
            base,
            ForkPoint.at_seq(1),
            provider=_Null(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
            state_dir=_state(tmp_path),
            max_tokens=500,
            max_cost=3.0,
            pricing=config.pricing,
        )
        try:
            assert forked.agent.spec.budget == expected_budget
            assert forked.agent.prices == config.pricing
            assert forked.agent.snapshot_store is not None
            assert forked.agent.snapshot_store.root == forked.info.snapshot_dir
            assert forked.agent.snapshot_store.root != base.snapshot_dir
        finally:
            forked.close()


# --------------------------------------------------------------------------- #
# 10. 确定性守卫（元测试）
# --------------------------------------------------------------------------- #


_FORBIDDEN_DETERMINISM_IMPORTS = frozenset({"time", "random", "uuid", "datetime"})


def _forbidden_imports(source: str) -> set[str]:
    """从源码文本里找出会引入时间/随机性的顶层导入（守卫本体，供元测试注入）。"""
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    return imported & _FORBIDDEN_DETERMINISM_IMPORTS


class TestDeterminismGuard:
    @pytest.mark.parametrize(
        "module",
        ["src/meteor/agent/budget.py", "src/meteor/agent/undo.py"],
    )
    def test_decision_modules_do_not_import_time_or_random(self, module: str) -> None:
        assert _forbidden_imports(Path(module).read_text(encoding="utf-8")) == set()

    @pytest.mark.parametrize(
        "injected",
        [
            "import time\n",
            "from datetime import datetime\n",
            "import random\n",
            "import uuid\n",
            "from time import monotonic\n",
        ],
    )
    def test_guard_turns_red_when_a_time_dependency_is_injected(self, injected: str) -> None:
        """元测试：把时间/随机依赖注入到干净源码里，守卫必须变红。"""
        clean = "def decide(events):\n    return len(events)\n"
        assert _forbidden_imports(clean) == set()
        assert _forbidden_imports(injected + clean) != set(), (
            "注入时间/随机依赖后守卫必须报出来，否则它只是装饰"
        )

    def test_decisions_are_replay_deterministic(self) -> None:
        """同一份日志重放三次，预算账本与 undo 规划逐项相同。"""
        from meteor.agent.budget import project_budget
        from meteor.agent.undo import plan_undo
        from meteor.context import InMemoryLog

        log = InMemoryLog()
        log.append(
            AssistantMessageEvent(
                agent_id="root",
                message=Message.assistant("第一段"),
                finish_reason="stop",
                usage=Usage(prompt_tokens=10, completion_tokens=2),
            )
        )
        source = list(log.all_events())
        for _ in range(3):
            replay = InMemoryLog()
            for event in source:
                replay.append(event)
            assert project_budget(replay, "root") == project_budget(log, "root")
            assert plan_undo(replay.events_for("root")) == plan_undo(log.events_for("root"))
