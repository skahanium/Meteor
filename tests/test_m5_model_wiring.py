"""M5-3 / M5-4 接线测试：配置加载、模型栈装配、CLI 端到端与会话重绑。"""

from __future__ import annotations

import io
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from meteor.app.cli import async_main
from meteor.app.model_wiring import ModelStack, build_model_stack
from meteor.app.session_wiring import resume_session, start_new_session
from meteor.config import DEFAULT_BASE_URL, Config, load_config
from meteor.model import (
    FallbackProvider,
    ModelProvider,
    RetryingProvider,
)
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies, parse_script
from meteor.tools import create_builtin_registry
from meteor.types import (
    AgentSpec,
    Boundary,
    ModelAttemptEvent,
    ModelDegradedEvent,
    ModelRequest,
    ModelStreamEvent,
)


def _json_lines(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _empty_toml(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text("", encoding="utf-8")
    return path


def _argv(tmp_path: Path, fake: FakeModel, *extra: str) -> list[str]:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    state = tmp_path / "state"
    return [
        "-p",
        "任务",
        "--json",
        "--base-url",
        fake.base_url,
        "--workspace",
        str(ws),
        "--state-dir",
        str(state),
        *extra,
    ]


class TestConfigRetryAndFallback:
    def test_defaults(self, tmp_path: Path) -> None:
        cfg = load_config(env={}, config_path=_empty_toml(tmp_path))
        assert cfg.retry_max_attempts == 3
        assert cfg.retry_base_delay == 0.5
        assert cfg.fallback_models == ()

    def test_env_and_toml_precedence(self, tmp_path: Path) -> None:
        toml = tmp_path / "config.toml"
        toml.write_text(
            "\n".join(
                [
                    "retry_max_attempts = 5",
                    "retry_base_delay = 0.25",
                    'fallback_models = ["from-toml-a", "from-toml-b"]',
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        cfg_toml = load_config(env={}, config_path=toml)
        assert cfg_toml.retry_max_attempts == 5
        assert cfg_toml.retry_base_delay == 0.25
        assert cfg_toml.fallback_models == ("from-toml-a", "from-toml-b")

        cfg_env = load_config(
            env={
                "METEOR_RETRY_MAX_ATTEMPTS": "2",
                "METEOR_RETRY_BASE_DELAY": "0.1",
                "METEOR_FALLBACK_MODELS": "env-a, env-b",
            },
            config_path=toml,
        )
        assert cfg_env.retry_max_attempts == 2
        assert cfg_env.retry_base_delay == 0.1
        assert cfg_env.fallback_models == ("env-a", "env-b")

        cfg_cli = load_config(
            overrides={
                "retry_max_attempts": 1,
                "retry_base_delay": 0.0,
                "fallback_models": ["cli-a"],
            },
            env={"METEOR_RETRY_MAX_ATTEMPTS": "8", "METEOR_FALLBACK_MODELS": "env-a"},
            config_path=toml,
        )
        assert cfg_cli.retry_max_attempts == 1
        assert cfg_cli.retry_base_delay == 0.0
        assert cfg_cli.fallback_models == ("cli-a",)

    @pytest.mark.parametrize(
        ("overrides", "match"),
        [
            ({"retry_max_attempts": 0}, "retry_max_attempts"),
            ({"retry_base_delay": -0.1}, "retry_base_delay"),
            ({"fallback_models": [""]}, "空字符串"),
            ({"fallback_models": [123]}, "字符串"),
        ],
    )
    def test_validation_errors(
        self, tmp_path: Path, overrides: dict[str, Any], match: str
    ) -> None:
        with pytest.raises(ValueError, match=match):
            load_config(overrides=overrides, env={}, config_path=_empty_toml(tmp_path))

    def test_fallback_models_string_with_spaces_is_trimmed(self, tmp_path: Path) -> None:
        cfg = load_config(
            overrides={"fallback_models": " a , b "},
            env={},
            config_path=_empty_toml(tmp_path),
        )
        assert cfg.fallback_models == ("a", "b")


class TestBuildModelStack:
    def test_retry_only_when_no_fallback(self) -> None:
        cfg = Config(model="m", base_url="http://127.0.0.1:1/v1", retry_max_attempts=2)
        stack = build_model_stack(cfg)
        assert isinstance(stack.provider, RetryingProvider)
        assert stack.recorder.agent is None
        assert len(stack.owners) == 1

    def test_retry_and_fallback_wrapping(self) -> None:
        cfg = Config(
            model="m",
            base_url="http://127.0.0.1:1/v1",
            retry_max_attempts=2,
            fallback_models=("backup-1", "backup-2"),
        )
        stack = build_model_stack(cfg)
        assert isinstance(stack.provider, FallbackProvider)
        assert isinstance(stack.provider.primary, RetryingProvider)
        assert [endpoint.model for endpoint in stack.provider.fallbacks] == [
            "backup-1",
            "backup-2",
        ]
        assert all(isinstance(ep.provider, RetryingProvider) for ep in stack.provider.fallbacks)
        assert len(stack.owners) == 3

    async def test_aclose_closes_all_clients(self) -> None:
        cfg = Config(
            model="m",
            base_url="http://127.0.0.1:1/v1",
            fallback_models=("backup",),
        )
        stack = build_model_stack(cfg)
        await stack.aclose()
        for owner in stack.owners:
            # 重复 aclose 安全；关闭后的客户端应为 None
            await owner.aclose()
            assert owner._client is None  # pyright: ignore[reportPrivateUsage]

    async def test_stack_satisfies_model_provider_protocol(self) -> None:
        cfg = Config(model="m", base_url="http://127.0.0.1:1/v1")
        stack = build_model_stack(cfg)
        provider: ModelProvider = stack
        assert hasattr(provider, "stream")
        await stack.aclose()


class TestCliRetryAndFallback:
    async def test_cli_retries_http_500_and_logs_attempt_event(self, tmp_path: Path) -> None:
        """真实 CLI 路径：500 一次 → 第二次成功；JSON 事件流含 model_attempt。"""
        script = parse_script(
            [
                {"type": "fault", "fault": "http_error", "status": 500},
                {"text": "重试后成功"},
            ]
        )
        out = io.StringIO()
        err = io.StringIO()
        with FakeModel(script) as fake:
            code = await async_main(
                [*_argv(tmp_path, fake, "--retry-max-attempts", "2", "--retry-base-delay", "0"),
                 "--state-dir", str(tmp_path / "state")],
                stdout=out,
                stderr=err,
            )
            assert len(fake.captures) == 2
        assert code == 0, err.getvalue()
        events = _json_lines(out.getvalue())
        attempts = [e for e in events if e["type"] == "model_attempt"]
        assert [e["attempt"] for e in attempts] == [1, 2]
        assert attempts[0]["error_kind"] == "ModelHTTPError"
        assert attempts[0]["status_code"] == 500
        assert attempts[1]["error_kind"] == ""
        assert any(e["type"] == "text_delta" and e["text"] == "重试后成功" for e in events)

    async def test_cli_default_max_attempts_is_one_request_per_success(
        self, tmp_path: Path
    ) -> None:
        """未触发重试时也记一条成功的 model_attempt（尝试次数可从日志数出来）。"""
        script = parse_replies([{"text": "一次成功"}])
        out = io.StringIO()
        with FakeModel(script) as fake:
            code = await async_main(_argv(tmp_path, fake), stdout=out)
        assert code == 0
        events = _json_lines(out.getvalue())
        attempts = [e for e in events if e["type"] == "model_attempt"]
        assert len(attempts) == 1
        assert attempts[0]["attempt"] == 1
        assert attempts[0]["max_attempts"] == 3
        assert attempts[0]["error_kind"] == ""

    async def test_cli_non_retryable_401_fails_without_second_request(
        self, tmp_path: Path
    ) -> None:
        script = parse_script(
            [{"type": "fault", "fault": "http_error", "status": 401}]
        )
        out = io.StringIO()
        with FakeModel(script) as fake:
            code = await async_main(
                [*_argv(tmp_path, fake), "--retry-max-attempts", "3"],
                stdout=out,
            )
            assert len(fake.captures) == 1
        assert code == 1
        events = _json_lines(out.getvalue())
        attempts = [e for e in events if e["type"] == "model_attempt"]
        assert len(attempts) == 1
        assert attempts[0]["status_code"] == 401
        assert any(e["type"] == "error" for e in events)

    async def test_cli_falls_back_to_configured_model_and_logs_degraded(
        self, tmp_path: Path
    ) -> None:
        """主模型重试耗尽 → 备用模型成功；日志有 model_degraded，抓包证明备用模型名。"""
        script = parse_script(
            [
                {"type": "fault", "fault": "http_error", "status": 500},
                {"type": "fault", "fault": "http_error", "status": 500},
                {"text": "备用模型回答"},
            ]
        )
        out = io.StringIO()
        with FakeModel(script) as fake:
            code = await async_main(
                [
                    *_argv(
                        tmp_path,
                        fake,
                        "--retry-max-attempts",
                        "2",
                        "--retry-base-delay",
                        "0",
                        "--fallback-model",
                        "backup-model",
                    )
                ],
                stdout=out,
            )
            captures = list(fake.captures)
        assert code == 0
        assert [c.request["model"] for c in captures] == [
            "deepseek-chat",
            "deepseek-chat",
            "backup-model",
        ]
        events = _json_lines(out.getvalue())
        degraded = [e for e in events if e["type"] == "model_degraded"]
        assert len(degraded) == 1
        assert degraded[0]["from_model"] == "deepseek-chat"
        assert degraded[0]["to_model"] == "backup-model"
        assert degraded[0]["attempts"] == 2
        attempts = [e for e in events if e["type"] == "model_attempt"]
        assert [(a["attempt"], a["error_kind"]) for a in attempts] == [
            (1, "ModelHTTPError"),
            (2, "ModelHTTPError"),
            (1, ""),
        ]
        assert any(e["type"] == "text_delta" and e["text"] == "备用模型回答" for e in events)

    async def test_cli_all_targets_fail_returns_error(self, tmp_path: Path) -> None:
        script = parse_script(
            [
                {"type": "fault", "fault": "http_error", "status": 500},
                {"type": "fault", "fault": "http_error", "status": 503},
            ]
        )
        out = io.StringIO()
        with FakeModel(script) as fake:
            code = await async_main(
                [
                    *_argv(
                        tmp_path,
                        fake,
                        "--retry-max-attempts",
                        "1",
                        "--fallback-model",
                        "backup-model",
                    )
                ],
                stdout=out,
            )
            assert len(fake.captures) == 2
        assert code == 1
        events = _json_lines(out.getvalue())
        assert any(e["type"] == "model_degraded" for e in events)
        assert any(e["type"] == "error" for e in events)
        assert events[-1]["type"] == "turn_finished"
        assert events[-1]["finish_reason"] == "error"

    async def test_cli_without_fallback_has_no_degraded_event(self, tmp_path: Path) -> None:
        script = parse_replies([{"text": "正常回答"}])
        out = io.StringIO()
        with FakeModel(script) as fake:
            code = await async_main(_argv(tmp_path, fake), stdout=out)
        assert code == 0
        events = _json_lines(out.getvalue())
        assert not any(e["type"] == "model_degraded" for e in events)


class _BindableNullProvider:
    """可绑定 agent 的空 provider（会话命令不调模型）。"""

    def __init__(self) -> None:
        self.bound: list[Any] = []

    def bind_agent(self, agent: Any) -> None:
        self.bound.append(agent)

    async def stream(
        self, request: ModelRequest, cancel: Any
    ) -> AsyncIterator[ModelStreamEvent]:
        _ = (request, cancel)
        raise AssertionError("不应调用模型")
        yield  # pragma: no cover  # pyright: ignore[reportUnreachable]


class TestSessionRebind:
    def test_start_session_binds_agent(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        provider = _BindableNullProvider()
        startup = start_new_session(
            model="m",
            workspace=ws,
            provider=provider,
            tools=create_builtin_registry(),
            spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=ws)),
            state_dir=tmp_path / "state",
        )
        try:
            assert provider.bound == [startup.agent]
        finally:
            startup.close()

    def test_resume_rebinds_agent_to_new_handle(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        provider = _BindableNullProvider()
        startup = start_new_session(
            model="m",
            workspace=ws,
            provider=provider,
            tools=create_builtin_registry(),
            spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=ws)),
            state_dir=tmp_path / "state",
        )
        info = startup.info
        startup.close()
        restored = resume_session(
            info.session_id,
            provider=provider,
            tools=create_builtin_registry(),
            state_dir=tmp_path / "state",
        )
        try:
            assert len(provider.bound) == 2
            assert provider.bound[-1] is restored.agent
            assert provider.bound[-1] is not startup.agent
        finally:
            restored.close()

    def test_model_stack_recorder_binds_to_current_agent(self, tmp_path: Path) -> None:
        cfg = Config(model="m", base_url="http://127.0.0.1:1/v1")
        stack: ModelStack = build_model_stack(cfg)
        ws = tmp_path / "ws"
        ws.mkdir()
        startup = start_new_session(
            model="m",
            workspace=ws,
            provider=stack,
            tools=create_builtin_registry(),
            spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=ws)),
            state_dir=tmp_path / "state",
        )
        try:
            assert stack.recorder.agent is startup.agent
            from meteor.model.retry import RetryAttempt

            stack.recorder.on_attempt(
                RetryAttempt(attempt=1, max_attempts=3, delay_ms=0, error_kind="", status_code=None)
            )
            stack.recorder.on_degraded("a", "b", "reason", 2)
            events = startup.agent.log.events_for("root")
            assert any(isinstance(e, ModelAttemptEvent) for e in events)
            assert any(isinstance(e, ModelDegradedEvent) for e in events)
        finally:
            startup.close()

    async def test_stack_default_base_url_used_in_config(self, tmp_path: Path) -> None:
        cfg = load_config(
            overrides={"fallback_models": ["backup"]},
            env={},
            config_path=_empty_toml(tmp_path),
        )
        assert cfg.base_url == DEFAULT_BASE_URL
        stack = build_model_stack(cfg)
        await stack.aclose()
