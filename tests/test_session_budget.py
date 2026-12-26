"""会话预算记录：显式指定的上限跟着会话走（M5 收口后的补充）。

此前恢复 / 分叉会话一律以本次启动的参数为准。``max_tokens`` / ``max_cost`` 是**会话累计**
上限，重启一次就清零——等于重启就能绕过上限。现在的规则与 model / workspace 一致：
**命令行显式指定 > 会话里记录的 > 本次启动的其余配置**（环境变量 / ``config.toml`` /
默认值）。只有显式给过的上限会写进 ``session.json``；``config.toml`` 里的值仍是每次启动
的默认值，所以之后收紧全局配置对旧会话照样生效。
"""

from __future__ import annotations

import io
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from meteor.app.cli import async_main
from meteor.app.session_wiring import (
    fork_session,
    resume_latest_session,
    resume_session,
    start_new_session,
)
from meteor.context.fork import ForkPoint
from meteor.session import (
    SessionBudget,
    SessionMetaError,
    SessionInfo,
    list_sessions,
    load_session,
    new_session,
    save_session_budget,
)
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies
from meteor.tools import create_builtin_registry
from meteor.types import (
    AssistantMessageEvent,
    Budget,
    Message,
    ModelRequest,
    TurnFinishedEvent,
    TurnStartedEvent,
    UserMessageEvent,
)


class _NullProvider:
    """这些用例不跑模型：一调用就说明路径错了。"""

    def stream(self, request: ModelRequest, cancel: Any) -> Any:
        raise AssertionError("不应调用模型")


def _state(tmp_path: Path) -> Path:
    return tmp_path / "state"


def _workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    return workspace


def _start(tmp_path: Path, **kwargs: Any) -> Any:
    return start_new_session(
        model="deepseek-chat",
        workspace=_workspace(tmp_path),
        provider=_NullProvider(),  # type: ignore[arg-type]
        tools=create_builtin_registry(),
        state_dir=_state(tmp_path),
        **kwargs,
    )


def _meta(info: SessionInfo) -> dict[str, Any]:
    raw = json.loads(info.meta_path.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return raw


def _rewrite_budget(info: SessionInfo, budget: Any) -> None:
    """直接改写 ``session.json`` 的 ``budget``（模拟旧文件或被改过的文件）。"""
    raw = _meta(info)
    if budget is None:
        raw.pop("budget", None)
    else:
        raw["budget"] = budget
    info.meta_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")


def _session_with_one_turn(tmp_path: Path, session_id: str = "20260101-000000-abc001", **kwargs: Any) -> SessionInfo:
    """建一个带完整一轮对话的会话（分叉点落在 turn 边界上）。"""
    startup = _start(tmp_path, session_id=session_id, **kwargs)
    agent = startup.agent
    agent.log.append(UserMessageEvent(agent_id="root", message=Message.user("问")))
    agent.log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
    agent.log.append(
        AssistantMessageEvent(agent_id="root", message=Message.assistant("答"), finish_reason="stop")
    )
    agent.log.append(TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop"))
    startup.close()
    return startup.info


# --------------------------------------------------------------------------- #
# 1. session.json 里的预算记录
# --------------------------------------------------------------------------- #


class TestSessionBudgetRecord:
    def test_records_only_pinned_dimensions(self, tmp_path: Path) -> None:
        info = new_session(
            model="m",
            workspace=_workspace(tmp_path),
            state_dir=_state(tmp_path),
            budget=SessionBudget(max_tokens=500, max_cost=1.5),
        )

        assert _meta(info)["budget"] == {"max_tokens": 500, "max_cost": 1.5}
        assert load_session(info.session_id, state_dir=_state(tmp_path)).budget == SessionBudget(
            max_tokens=500, max_cost=1.5
        )

    def test_session_without_pins_keeps_the_old_file_format(self, tmp_path: Path) -> None:
        info = new_session(model="m", workspace=_workspace(tmp_path), state_dir=_state(tmp_path))

        assert "budget" not in _meta(info), "没有钉住上限时不写 budget 键（旧格式不变）"
        assert set(_meta(info)) == {"session_id", "created", "model", "workspace", "log_version"}

    def test_old_metadata_without_budget_loads_as_nothing_pinned(self, tmp_path: Path) -> None:
        info = _session_with_one_turn(tmp_path)
        _rewrite_budget(info, None)

        loaded = load_session(info.session_id, state_dir=_state(tmp_path))

        assert loaded.budget == SessionBudget()
        assert loaded.budget.is_empty

    @pytest.mark.parametrize(
        "budget",
        [
            500,
            [500],
            {"max_tokens": "500"},
            {"max_tokens": 0},
            {"max_tokens": -5},
            {"max_tokens": 2.5},
            {"max_steps": True},
            {"max_cost": -1},
            {"unknown_limit": 1},
        ],
    )
    def test_malformed_budget_is_rejected(self, tmp_path: Path, budget: Any) -> None:
        info = _session_with_one_turn(tmp_path)
        _rewrite_budget(info, budget)

        with pytest.raises(SessionMetaError, match="budget"):
            load_session(info.session_id, state_dir=_state(tmp_path))

    def test_save_updates_only_the_budget_key_and_keeps_unknown_fields(
        self, tmp_path: Path
    ) -> None:
        info = _session_with_one_turn(tmp_path)
        raw = _meta(info)
        raw["future_field"] = {"kept": True}
        info.meta_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

        updated = save_session_budget(info, SessionBudget(max_steps=7))

        after = _meta(updated)
        assert after["budget"] == {"max_steps": 7}
        assert after["future_field"] == {"kept": True}, "将来版本写入的未知字段不能被抹掉"
        assert after["session_id"] == info.session_id
        assert updated.budget == SessionBudget(max_steps=7)
        assert load_session(info.session_id, state_dir=_state(tmp_path)).budget == SessionBudget(
            max_steps=7
        )

    def test_save_with_empty_budget_removes_the_key(self, tmp_path: Path) -> None:
        info = _session_with_one_turn(tmp_path, max_tokens=500)
        assert _meta(info)["budget"] == {"max_tokens": 500}

        updated = save_session_budget(info, SessionBudget())

        assert "budget" not in _meta(updated)
        assert not list(info.path.glob(".session.*.tmp")), "原子写入不留临时文件"

    @pytest.mark.skipif(sys.platform.startswith("win"), reason="Windows 用 ACL，无 POSIX 权限位")
    def test_save_keeps_the_metadata_file_mode(self, tmp_path: Path) -> None:
        info = _session_with_one_turn(tmp_path, max_tokens=500)
        os.chmod(info.meta_path, 0o640)

        save_session_budget(info, SessionBudget(max_tokens=900))

        assert stat.S_IMODE(os.stat(info.meta_path).st_mode) == 0o640, (
            "原子写回不能悄悄改变 session.json 的权限位"
        )

    def test_missing_metadata_file_is_a_meta_error(self, tmp_path: Path) -> None:
        info = _session_with_one_turn(tmp_path)
        info.meta_path.unlink()

        with pytest.raises(SessionMetaError, match="无法读取"):
            save_session_budget(info, SessionBudget(max_tokens=1))


# --------------------------------------------------------------------------- #
# 2. 新建会话：显式指定的上限生效并记录
# --------------------------------------------------------------------------- #


class TestNewSessionRecordsExplicitLimits:
    def test_explicit_arguments_are_effective_and_recorded(self, tmp_path: Path) -> None:
        startup = _start(tmp_path, max_tokens=500, max_cost=1.5)
        try:
            assert startup.agent.spec.budget == Budget(max_steps=30, max_tokens=500, max_cost=1.5)
            assert startup.info.budget == SessionBudget(max_tokens=500, max_cost=1.5)
            assert _meta(startup.info)["budget"] == {"max_tokens": 500, "max_cost": 1.5}
            assert startup.budget_note == "预算上限已记录到会话：max_tokens=500、max_cost=1.5"
        finally:
            startup.close()

    def test_without_arguments_nothing_is_recorded(self, tmp_path: Path) -> None:
        startup = _start(tmp_path)
        try:
            assert startup.agent.spec.budget == Budget()
            assert startup.info.budget == SessionBudget()
            assert startup.budget_note == ""
        finally:
            startup.close()

    def test_max_steps_is_recorded_only_when_given(self, tmp_path: Path) -> None:
        startup = _start(tmp_path, max_steps=5)
        try:
            assert startup.agent.spec.budget == Budget(max_steps=5)
            assert startup.info.budget == SessionBudget(max_steps=5)
        finally:
            startup.close()

    def test_spec_is_effective_but_only_command_line_pins_are_recorded(
        self, tmp_path: Path
    ) -> None:
        """CLI 新建会话：``spec`` 里是解析过的全部配置，只有命令行给过的维度才跟着会话走。"""
        from meteor.types import AgentSpec, Boundary

        spec = AgentSpec(
            name="root",
            model="deepseek-chat",
            boundary=Boundary(workspace=_workspace(tmp_path)),
            budget=Budget(max_tokens=100_000),  # 例如来自 config.toml
        )
        startup = _start(
            tmp_path, spec=spec, budget_pins=SessionBudget(max_tokens=500), max_tokens=100_000
        )
        try:
            assert startup.agent.spec.budget == Budget(max_steps=30, max_tokens=100_000), (
                "本次运行以解析后的配置为准"
            )
            assert startup.info.budget == SessionBudget(max_tokens=500), (
                "只有命令行显式给过的上限被记录"
            )
        finally:
            startup.close()

    def test_spec_dimensions_that_differ_from_defaults_are_recorded(self, tmp_path: Path) -> None:
        from meteor.types import AgentSpec, Boundary

        spec = AgentSpec(
            name="root",
            model="deepseek-chat",
            boundary=Boundary(workspace=_workspace(tmp_path)),
            budget=Budget(max_steps=30, max_tokens=800),
        )
        startup = _start(tmp_path, spec=spec)
        try:
            assert startup.info.budget == SessionBudget(max_tokens=800)
        finally:
            startup.close()


# --------------------------------------------------------------------------- #
# 3. 恢复会话：沿用记录，显式指定则覆盖并更新
# --------------------------------------------------------------------------- #


class TestResumeInheritsBudget:
    def _resume(self, tmp_path: Path, session_id: str, **kwargs: Any) -> Any:
        return resume_session(
            session_id,
            provider=_NullProvider(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
            state_dir=_state(tmp_path),
            **kwargs,
        )

    def test_resume_without_arguments_inherits_the_record(self, tmp_path: Path) -> None:
        base = _session_with_one_turn(tmp_path, max_tokens=500, max_cost=2)

        restored = self._resume(tmp_path, base.session_id)
        try:
            assert restored.agent.spec.budget == Budget(max_steps=30, max_tokens=500, max_cost=2)
            assert restored.budget_note == "预算上限沿用会话记录：max_tokens=500、max_cost=2"
        finally:
            restored.close()

    def test_explicit_argument_overrides_and_updates_the_record(self, tmp_path: Path) -> None:
        base = _session_with_one_turn(tmp_path, max_tokens=500)

        overridden = self._resume(tmp_path, base.session_id, max_tokens=900)
        try:
            assert overridden.agent.spec.budget.max_tokens == 900
            assert overridden.budget_note == "预算上限已更新会话记录：max_tokens=900"
            assert overridden.info.budget == SessionBudget(max_tokens=900)
        finally:
            overridden.close()

        assert load_session(base.session_id, state_dir=_state(tmp_path)).budget == SessionBudget(
            max_tokens=900
        ), "不带参数再恢复一次也应是新值"
        again = self._resume(tmp_path, base.session_id)
        try:
            assert again.agent.spec.budget.max_tokens == 900
        finally:
            again.close()

    def test_one_explicit_dimension_keeps_the_other_recorded_dimensions(self, tmp_path: Path) -> None:
        base = _session_with_one_turn(tmp_path, max_tokens=500, max_cost=2)

        restored = self._resume(tmp_path, base.session_id, max_cost=3)
        try:
            assert restored.agent.spec.budget == Budget(max_steps=30, max_tokens=500, max_cost=3)
            assert restored.info.budget == SessionBudget(max_tokens=500, max_cost=3)
        finally:
            restored.close()

    def test_launch_config_applies_when_nothing_is_recorded_and_loses_to_the_record(
        self, tmp_path: Path
    ) -> None:
        unpinned = _session_with_one_turn(tmp_path)
        pinned = _session_with_one_turn(
            tmp_path, session_id="20260101-000000-abc002", max_tokens=500
        )

        from_config = self._resume(
            tmp_path, unpinned.session_id, fallback_budget=Budget(max_tokens=1000)
        )
        try:
            assert from_config.agent.spec.budget.max_tokens == 1000, "没钉住：跟随本次启动的配置"
            assert from_config.info.budget == SessionBudget(), "配置文件里的值不被记录"
        finally:
            from_config.close()

        wins = self._resume(
            tmp_path, pinned.session_id, fallback_budget=Budget(max_tokens=1000)
        )
        try:
            assert wins.agent.spec.budget.max_tokens == 500, "钉住的上限优先于本次启动的配置"
        finally:
            wins.close()

    def test_resume_with_spec_pins_its_non_default_dimensions(self, tmp_path: Path) -> None:
        from meteor.types import AgentSpec, Boundary

        base = _session_with_one_turn(tmp_path, max_tokens=500)
        spec = AgentSpec(
            name="root",
            model="deepseek-chat",
            boundary=Boundary(workspace=_workspace(tmp_path)),
            budget=Budget(max_tokens=800, max_cost=2.5),
        )

        restored = self._resume(tmp_path, base.session_id, spec=spec)
        try:
            assert restored.agent.spec.budget == Budget(max_steps=30, max_tokens=800, max_cost=2.5)
            assert restored.info.budget == SessionBudget(max_tokens=800, max_cost=2.5)
        finally:
            restored.close()

    def test_resume_latest_session_follows_the_same_rule(self, tmp_path: Path) -> None:
        # 会话列表按 (created, session_id) 倒序；同一秒内创建的两个会话 ``created`` 相同，
        # 所以让目标会话的 ID 字典序更大，它才排第一。
        _session_with_one_turn(
            tmp_path, session_id="20260101-000000-aaa001", max_tokens=100
        )
        latest = _session_with_one_turn(
            tmp_path, session_id="20260101-000000-zzz002", max_tokens=500, max_steps=4
        )

        restored = resume_latest_session(
            provider=_NullProvider(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
            state_dir=_state(tmp_path),
            workspace=_workspace(tmp_path),
        )
        try:
            assert restored.info.session_id == latest.session_id
            assert restored.agent.spec.budget == Budget(max_steps=4, max_tokens=500)
        finally:
            restored.close()


# --------------------------------------------------------------------------- #
# 4. 分叉：继承源会话的记录，显式指定只改新会话
# --------------------------------------------------------------------------- #


class TestForkInheritsBudget:
    def _fork(self, tmp_path: Path, base: SessionInfo, **kwargs: Any) -> Any:
        return fork_session(
            base,
            ForkPoint.at_seq(4),
            provider=_NullProvider(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
            state_dir=_state(tmp_path),
            **kwargs,
        )

    def test_fork_without_arguments_inherits_the_base_record(self, tmp_path: Path) -> None:
        base = _session_with_one_turn(tmp_path, max_tokens=500)

        forked = self._fork(tmp_path, base)
        try:
            assert forked.agent.spec.budget.max_tokens == 500
            assert forked.info.budget == SessionBudget(max_tokens=500)
            assert forked.budget_note == "预算上限沿用源会话的记录：max_tokens=500"
        finally:
            forked.close()

    def test_explicit_argument_is_recorded_on_the_fork_only(self, tmp_path: Path) -> None:
        base = _session_with_one_turn(tmp_path, max_tokens=500)

        forked = self._fork(tmp_path, base, max_tokens=700)
        try:
            assert forked.agent.spec.budget.max_tokens == 700
            assert forked.info.budget == SessionBudget(max_tokens=700)
            assert forked.budget_note == "预算上限已记录到分叉会话：max_tokens=700"
        finally:
            forked.close()

        assert load_session(base.session_id, state_dir=_state(tmp_path)).budget == SessionBudget(
            max_tokens=500
        ), "分叉不改动源会话"

    def test_repl_style_fork_with_the_running_spec_keeps_limits(self, tmp_path: Path) -> None:
        """REPL 的 ``/fork`` 传入当前句柄的 ``spec``：其中非默认的维度视同显式指定。"""
        from meteor.types import AgentSpec, Boundary

        base = _session_with_one_turn(tmp_path)
        spec = AgentSpec(
            name="root",
            model="deepseek-chat",
            boundary=Boundary(workspace=_workspace(tmp_path)),
            budget=Budget(max_tokens=800),
        )

        forked = self._fork(tmp_path, base, spec=spec)
        try:
            assert forked.agent.spec.budget.max_tokens == 800
            assert forked.info.budget == SessionBudget(max_tokens=800)
        finally:
            forked.close()

    def test_fork_of_an_unpinned_session_uses_launch_config(self, tmp_path: Path) -> None:
        base = _session_with_one_turn(tmp_path)

        forked = self._fork(tmp_path, base, fallback_budget=Budget(max_tokens=1000))
        try:
            assert forked.agent.spec.budget.max_tokens == 1000
            assert forked.info.budget == SessionBudget()
        finally:
            forked.close()


# --------------------------------------------------------------------------- #
# 5. 真实 CLI：重启不再清零累计上限
# --------------------------------------------------------------------------- #


def _cli_args(tmp_path: Path, fake: FakeModel, *extra: str) -> list[str]:
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    config = tmp_path / "config.toml"
    if not config.exists():
        config.write_text("", encoding="utf-8")
    return [
        "--base-url",
        fake.base_url,
        "--workspace",
        str(workspace),
        "--state-dir",
        str(_state(tmp_path)),
        "--config",
        str(config),
        *extra,
    ]


def _json_lines(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _typed(events: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [event for event in events if event["type"] == kind]


def _reply(text: str, prompt_tokens: int, completion_tokens: int) -> dict[str, Any]:
    return {
        "text": text,
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    }


async def _run(tmp_path: Path, script: Any, *extra: str) -> tuple[int, list[dict[str, Any]], str]:
    out, err = io.StringIO(), io.StringIO()
    with FakeModel(script) as fake:
        code = await async_main(_cli_args(tmp_path, fake, *extra), stdout=out, stderr=err)
    assert not err.getvalue(), f"stderr 不应有输出：{err.getvalue()}"
    return code, _json_lines(out.getvalue()), err.getvalue()


class TestCliBudgetInheritance:
    async def test_restart_no_longer_resets_the_cumulative_token_cap(
        self, tmp_path: Path
    ) -> None:
        """第一轮用 70 token（上限 100）；恢复后不带参数再跑一轮 55 → 累计 125，必须停下。"""
        code, _events, _ = await _run(
            tmp_path,
            parse_replies([_reply("第一轮", 60, 10)]),
            "-p",
            "第一轮",
            "--json",
            "--max-tokens",
            "100",
        )
        assert code == 0
        session = list_sessions(state_dir=_state(tmp_path))[0]

        code, events, _ = await _run(
            tmp_path,
            parse_replies([_reply("第二轮", 50, 5)]),
            "--session",
            session.session_id,
            "-p",
            "第二轮",
            "--json",
        )

        exhausted = _typed(events, "budget_exhausted")
        assert code == 0
        assert [(e["limit"], e["used"], e["limit_value"]) for e in exhausted] == [
            ("max_tokens", 125, 100)
        ], "恢复会话后累计用量继续计入，重启不能绕过上限"
        assert _typed(events, "turn_finished")[-1]["finish_reason"] == "max_tokens"

    async def test_control_without_a_recorded_cap_the_same_flow_continues(
        self, tmp_path: Path
    ) -> None:
        code, _events, _ = await _run(
            tmp_path, parse_replies([_reply("第一轮", 60, 10)]), "-p", "第一轮", "--json"
        )
        assert code == 0
        session = list_sessions(state_dir=_state(tmp_path))[0]

        _code, events, _ = await _run(
            tmp_path,
            parse_replies([_reply("第二轮", 50, 5)]),
            "--session",
            session.session_id,
            "-p",
            "第二轮",
            "--json",
        )

        assert _typed(events, "budget_exhausted") == []
        assert _typed(events, "turn_finished")[-1]["finish_reason"] == "stop"

    async def test_explicit_flag_on_resume_overrides_the_record(self, tmp_path: Path) -> None:
        code, _events, _ = await _run(
            tmp_path,
            parse_replies([_reply("第一轮", 60, 10)]),
            "-p",
            "第一轮",
            "--json",
            "--max-tokens",
            "100",
        )
        assert code == 0
        session = list_sessions(state_dir=_state(tmp_path))[0]

        _code, events, _ = await _run(
            tmp_path,
            parse_replies([_reply("第二轮", 50, 5)]),
            "--session",
            session.session_id,
            "-p",
            "第二轮",
            "--json",
            "--max-tokens",
            "1000",
        )

        assert _typed(events, "budget_exhausted") == []
        restored = _typed(events, "session_restored")[0]
        assert restored["budget"] == {"max_steps": 30, "max_tokens": 1000, "max_cost": None}
        assert restored["budget_note"] == "预算上限已更新会话记录：max_tokens=1000"
        assert load_session(session.session_id, state_dir=_state(tmp_path)).budget == SessionBudget(
            max_tokens=1000
        )

    async def test_session_restored_event_reports_the_inherited_budget(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "config.toml").write_text(
            "[pricing]\ninput = 2.0\ncached = 0.5\ncache_creation = 2.5\noutput = 8.0\n",
            encoding="utf-8",
        )
        code, _events, _ = await _run(
            tmp_path,
            parse_replies([_reply("第一轮", 60, 10)]),
            "-p",
            "第一轮",
            "--json",
            "--max-tokens",
            "100",
            "--max-cost",
            "2.5",
        )
        assert code == 0
        session = list_sessions(state_dir=_state(tmp_path))[0]

        _code, events, _ = await _run(
            tmp_path,
            parse_replies([_reply("第二轮", 50, 5)]),
            "--resume",
            "-p",
            "第二轮",
            "--json",
            "--max-tokens",
            "1000",
        )

        restored = _typed(events, "session_restored")[0]
        assert restored["session_id"] == session.session_id
        assert restored["budget"] == {"max_steps": 30, "max_tokens": 1000, "max_cost": 2.5}, (
            "token 上限由命令行覆盖，成本上限沿用会话记录"
        )
        assert "max_cost=2.5" in restored["budget_note"]

    async def test_fork_inherits_the_record(self, tmp_path: Path) -> None:
        code, _events, _ = await _run(
            tmp_path,
            parse_replies([_reply("第一轮", 60, 10)]),
            "-p",
            "第一轮",
            "--json",
            "--max-tokens",
            "100",
        )
        assert code == 0
        base = list_sessions(state_dir=_state(tmp_path))[0]

        _code, events, _ = await _run(
            tmp_path,
            parse_replies([_reply("分叉后", 50, 5)]),
            "--fork-at",
            "1",
            "-p",
            "分叉后",
            "--json",
        )

        restored = _typed(events, "session_restored")[0]
        assert restored["kind"] == "forked"
        assert restored["base_session_id"] == base.session_id
        assert restored["budget"]["max_tokens"] == 100
        fork_id = restored["session_id"]
        assert load_session(fork_id, state_dir=_state(tmp_path)).budget == SessionBudget(
            max_tokens=100
        )

    async def test_text_mode_tells_where_the_limits_come_from(self, tmp_path: Path) -> None:
        code, _events, _ = await _run(
            tmp_path,
            parse_replies([_reply("第一轮", 60, 10)]),
            "-p",
            "第一轮",
            "--json",
            "--max-tokens",
            "100",
        )
        assert code == 0
        session = list_sessions(state_dir=_state(tmp_path))[0]
        out = io.StringIO()
        with FakeModel(parse_replies([_reply("第二轮", 20, 5)])) as fake:
            code = await async_main(
                _cli_args(tmp_path, fake, "--session", session.session_id, "-p", "第二轮"),
                stdout=out,
                stderr=io.StringIO(),
            )

        assert code == 0
        assert "预算上限沿用会话记录：max_tokens=100" in out.getvalue()

    async def test_config_file_values_are_not_pinned(self, tmp_path: Path) -> None:
        """``config.toml`` 里的上限是每次启动的默认值：以后改了，对旧会话照样生效。"""
        config = tmp_path / "config.toml"
        config.write_text("max_tokens = 100\n", encoding="utf-8")
        with FakeModel(parse_replies([_reply("第一轮", 10, 5)])) as fake:
            code = await async_main(
                _cli_args(tmp_path, fake, "-p", "第一轮", "--json"), stdout=io.StringIO()
            )
        assert code == 0
        session = list_sessions(state_dir=_state(tmp_path))[0]
        assert session.budget == SessionBudget(), "配置文件里的值不写进会话"

        config.write_text("max_tokens = 100000\n", encoding="utf-8")
        _code, events, _ = await _run(
            tmp_path,
            parse_replies([_reply("第二轮", 50, 5)]),
            "--resume",
            "-p",
            "第二轮",
            "--json",
        )

        assert _typed(events, "session_restored")[0]["budget"]["max_tokens"] == 100000

    async def test_recorded_limit_wins_over_a_changed_config_file(self, tmp_path: Path) -> None:
        config = tmp_path / "config.toml"
        config.write_text("max_tokens = 100000\n", encoding="utf-8")
        with FakeModel(parse_replies([_reply("第一轮", 60, 10)])) as fake:
            code = await async_main(
                _cli_args(tmp_path, fake, "-p", "第一轮", "--json", "--max-tokens", "100"),
                stdout=io.StringIO(),
            )
        assert code == 0

        _code, events, _ = await _run(
            tmp_path,
            parse_replies([_reply("第二轮", 50, 5)]),
            "--resume",
            "-p",
            "第二轮",
            "--json",
        )

        exhausted = _typed(events, "budget_exhausted")
        assert [(e["limit"], e["used"], e["limit_value"]) for e in exhausted] == [
            ("max_tokens", 125, 100)
        ], "命令行显式给过的上限跟着会话走，不被之后的配置文件放宽"


class TestSessionListingShowsRecordedLimits:
    def test_listing_has_a_budget_column(self, tmp_path: Path) -> None:
        from meteor.app.session_wiring import describe_sessions

        _session_with_one_turn(tmp_path, session_id="20260101-000000-aaa001")
        _session_with_one_turn(
            tmp_path,
            session_id="20260101-000000-zzz002",
            max_tokens=500,
            max_cost=2.5,
        )

        lines = describe_sessions(state_dir=_state(tmp_path)).splitlines()

        assert lines[0] == "# created\tsession_id\tmodel\tevents\tbudget"
        newest, older = lines[1].split("\t"), lines[2].split("\t")
        assert newest[1] == "20260101-000000-zzz002", "按创建时间倒序"
        assert newest[4] == "max_tokens=500,max_cost=2.5"
        assert older[1] == "20260101-000000-aaa001"
        assert older[4] == "-", "没有记录上限的会话显示 -"

    async def test_inherited_cost_limit_without_pricing_table_warns(self, tmp_path: Path) -> None:
        """上限沿用了会话记录，但本次启动没有价目表：同样要提示它不会生效。"""
        (tmp_path / "config.toml").write_text(
            "[pricing]\ninput = 2.0\ncached = 0.5\ncache_creation = 2.5\noutput = 8.0\n",
            encoding="utf-8",
        )
        code, _events, _ = await _run(
            tmp_path,
            parse_replies([_reply("第一轮", 10, 5)]),
            "-p",
            "第一轮",
            "--json",
            "--max-cost",
            "2",
        )
        assert code == 0
        session = list_sessions(state_dir=_state(tmp_path))[0]
        assert session.budget == SessionBudget(max_cost=2)

        (tmp_path / "config.toml").write_text("", encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with FakeModel(parse_replies([_reply("第二轮", 10, 5)])) as fake:
            code = await async_main(
                _cli_args(tmp_path, fake, "--resume", "-p", "第二轮", "--json"),
                stdout=out,
                stderr=err,
            )

        assert code == 0
        assert "max_cost=2" in err.getvalue() and "成本上限不会生效" in err.getvalue()
        restored = _json_lines(out.getvalue())
        assert [e for e in restored if e["type"] == "session_restored"][0]["budget"][
            "max_cost"
        ] == 2
