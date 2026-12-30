"""TUI ``/keys`` 命令、密钥捕获态与模型栈热切换的测试（ADR-0027）。

全部用文件存储（``METEOR_KEY_BACKEND=file``）与临时路径，绝不触碰真实钥匙串。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, cast

import pytest
from textual.widgets import Input

from meteor.agent.handle import AgentHandle
from meteor.app.model_wiring import ModelStack, build_model_stack, replace_model_stack
from meteor.app.tui import MeteorApp, parse_keys_set
from meteor.config import Config
from meteor.credentials import KeysStore
from meteor.testing.scripted import ScriptedProvider
from meteor.testing.tree_harness import build_agent
from meteor.types import AgentSpec, Boundary


def _store(tmp_path: Path) -> KeysStore:
    return KeysStore(tmp_path / "keys.toml", env={"METEOR_KEY_BACKEND": "file"})


def _root(provider: Any, tmp_path: Path) -> AgentHandle:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    root = build_agent(provider, agent_id="root", workspace=ws, max_steps=8)
    root.spec = AgentSpec(name="root", model="deepseek-chat", boundary=Boundary(workspace=ws))
    return root


def _stack_root(tmp_path: Path) -> AgentHandle:
    """带真实 ModelStack 的根（热切换要求节点模型是 ModelStack）。"""
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    config = Config(api_key="sk-initial", base_url="https://initial.example/v1", model="m-initial")
    stack = build_model_stack(config)
    root = build_agent(ScriptedProvider({}), agent_id="root", workspace=ws, max_steps=8)
    root.spec = AgentSpec(name="root", model="m-initial", boundary=Boundary(workspace=ws))
    root.model = stack
    return root


async def _submit(app: MeteorApp, text: str) -> None:
    prompt = app.query_one("#prompt", Input)
    prompt.value = text
    await prompt.action_submit()
    await _settle(app)


async def _settle(app: MeteorApp) -> None:
    for _ in range(6):
        await asyncio.sleep(0)
    for _ in range(6):
        await asyncio.sleep(0)


def _notices(app: MeteorApp) -> str:
    return "\n".join(app.notices_history)


class TestParseKeysSet:
    def test_parses_name_and_flags(self) -> None:
        request, errors = parse_keys_set("work --base-url https://api.x/v1 --model m1 --storage file --activate")
        assert errors == []
        assert request is not None
        assert request.name == "work"
        assert request.base_url == "https://api.x/v1"
        assert request.model == "m1"
        assert request.storage == "file"
        assert request.activate is True

    def test_defaults(self) -> None:
        request, errors = parse_keys_set("work")
        assert errors == []
        assert request is not None
        assert request.storage == "auto"
        assert request.activate is False

    def test_rejects_unknown_flag_and_bad_storage(self) -> None:
        request, errors = parse_keys_set("work --bogus x")
        assert request is None
        assert any("不认识的参数" in line for line in errors)
        request, errors = parse_keys_set("work --storage nope")
        assert request is None
        assert any("--storage" in line for line in errors)

    def test_usage_when_empty(self) -> None:
        request, errors = parse_keys_set("")
        assert request is None
        assert any("/keys set" in line for line in errors)


class TestKeysTui:
    async def test_help_lists_keys(self, tmp_path: Path) -> None:
        app = MeteorApp(_root(ScriptedProvider({}), tmp_path), keys_store=_store(tmp_path))
        async with app.run_test():
            await _submit(app, "/help")
        assert "/keys" in _notices(app)

    async def test_list_shows_profiles_without_secret(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set_profile("work", "sk-secret-1", base_url="https://api.example/v1", storage="file")
        store.set_profile("home", "sk-secret-2", storage="file")
        app = MeteorApp(_root(ScriptedProvider({}), tmp_path), keys_store=store)
        async with app.run_test():
            await _submit(app, "/keys")
            text = _notices(app)
        assert "sk-secret-1" not in text
        assert "sk-secret-2" not in text
        assert "* work" in text
        assert "home" in text
        assert "https://api.example/v1" in text

    async def test_set_enters_password_capture_and_saves_without_leaking(
        self, tmp_path: Path
    ) -> None:
        store = _store(tmp_path)
        app = MeteorApp(
            _root(ScriptedProvider({}), tmp_path),
            config=Config(api_key="", base_url="https://api.example/v1", model="m"),
            base_config=Config(api_key="", base_url="https://api.example/v1", model="m"),
            keys_store=store,
        )
        async with app.run_test():
            await _submit(app, "/keys set work --base-url https://api.example/v1 --storage file")
            prompt = app.query_one("#prompt", Input)
            assert prompt.password is True
            assert "work" in prompt.placeholder
            assert app._capture is not None  # pyright: ignore[reportPrivateUsage]

            # 在捕获态提交密钥：走 Input.Submitted → _finish_secret_capture
            prompt.value = "sk-captured-secret"
            await prompt.action_submit()
            await _settle(app)
            await _settle(app)
            assert prompt.password is False
            assert prompt.placeholder == "输入任务，或 /help 查看命令"
            assert app._capture is None  # pyright: ignore[reportPrivateUsage]
        text = _notices(app)
        assert "sk-captured-secret" not in text
        assert "已保存配置档案 work" in text
        assert store.has_profile("work")
        assert store.get_secret("work") == "sk-captured-secret"

    async def test_escape_cancels_capture(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        app = MeteorApp(_root(ScriptedProvider({}), tmp_path), keys_store=store)
        async with app.run_test():
            await _submit(app, "/keys set work --storage file")
            prompt = app.query_one("#prompt", Input)
            assert prompt.password is True
            app.action_cancel_capture()
            assert prompt.password is False
            assert app._capture is None  # pyright: ignore[reportPrivateUsage]
            assert not store.has_profile("work")
        assert "已取消" in _notices(app)

    async def test_ctrl_c_in_capture_cancels(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        app = MeteorApp(_root(ScriptedProvider({}), tmp_path), keys_store=store)
        async with app.run_test():
            await _submit(app, "/keys set work --storage file")
            assert app.query_one("#prompt", Input).password is True
            app.action_cancel_turn()
            assert app.query_one("#prompt", Input).password is False
            assert app._capture is None  # pyright: ignore[reportPrivateUsage]
        assert not store.has_profile("work")

    async def test_use_hot_switches_model_stack(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set_profile(
            "other",
            "sk-other",
            base_url="https://other.example/v1",
            model="m-other",
            storage="file",
        )
        root = _stack_root(tmp_path)
        old_stack = root.model
        assert isinstance(old_stack, ModelStack)
        closed: list[bool] = []

        async def fake_aclose() -> None:
            closed.append(True)

        old_stack.aclose = fake_aclose  # type: ignore[method-assign]
        base = Config(api_key="sk-initial", base_url="https://initial.example/v1", model="m-initial")
        app = MeteorApp(root, config=base, base_config=base, keys_store=store)
        async with app.run_test():
            await _submit(app, "/keys use other")
        assert root.model is not old_stack
        assert isinstance(root.model, ModelStack)
        assert closed == [True], "旧模型栈在切换成功后要关闭"
        assert app.config is not None
        assert app.config.api_key == "sk-other"
        assert app.config.base_url == "https://other.example/v1"
        assert app.config.model == "m-other"
        assert root.spec.model == "m-other"
        assert "已切换到配置档案 other" in _notices(app)
        assert "sk-other" not in _notices(app)
        await root.model.aclose()

    async def test_use_rebuilds_children_with_their_own_recorder(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set_profile("other", "sk-other", model="m-other", storage="file")
        root = _stack_root(tmp_path)
        child = build_agent(ScriptedProvider({}), agent_id="child", workspace=tmp_path / "ws", max_steps=4)
        child.spec = AgentSpec(name="child", model="m-initial", boundary=Boundary(workspace=tmp_path / "ws"))
        root_stack = cast(ModelStack, root.model)
        child.model = root_stack.with_agent(child)
        root.children.append(child)
        base = Config(api_key="sk-initial", base_url="https://initial.example/v1", model="m-initial")
        app = MeteorApp(root, config=base, base_config=base, keys_store=store)
        async with app.run_test():
            await _submit(app, "/keys use other")
        assert isinstance(root.model, ModelStack)
        assert isinstance(child.model, ModelStack)
        assert child.model is not root.model, "子节点要拿到自己的 with_agent 视图"
        assert child.model.recorder.agent is child
        assert child.spec.model == "m-other"
        await root.model.aclose()

    async def test_use_refused_while_turn_running(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set_profile("other", "sk-other", storage="file")
        root = _stack_root(tmp_path)
        old_stack = root.model
        base = Config(api_key="sk-initial", model="m-initial")
        app = MeteorApp(root, config=base, base_config=base, keys_store=store)
        async with app.run_test():
            app.open_turns["root"] = "turn-1"
            await _submit(app, "/keys use other")
        assert root.model is old_stack
        assert "当前轮还在运行" in _notices(app)

    async def test_use_unknown_profile_keeps_stack(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        root = _stack_root(tmp_path)
        old_stack = root.model
        base = Config(api_key="sk-initial", model="m-initial")
        app = MeteorApp(root, config=base, base_config=base, keys_store=store)
        async with app.run_test():
            await _submit(app, "/keys use nope")
        assert root.model is old_stack
        assert "切换配置档案失败" in _notices(app)
        await cast(ModelStack, old_stack).aclose()

    async def test_remove_active_profile_refused(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set_profile("work", "sk-work", storage="file")
        app = MeteorApp(_root(ScriptedProvider({}), tmp_path), keys_store=store)
        async with app.run_test():
            await _submit(app, "/keys remove work --yes")
        assert store.has_profile("work")
        assert "当前 active" in _notices(app)

    async def test_remove_inactive_profile(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set_profile("work", "sk-work", storage="file")
        store.set_profile("old", "sk-old", storage="file")
        app = MeteorApp(_root(ScriptedProvider({}), tmp_path), keys_store=store)
        async with app.run_test():
            await _submit(app, "/keys remove old --yes")
        assert not store.has_profile("old")
        assert "已删除配置档案 old" in _notices(app)

    async def test_without_keys_store_reports_unavailable(self, tmp_path: Path) -> None:
        app = MeteorApp(_root(ScriptedProvider({}), tmp_path))
        async with app.run_test():
            await _submit(app, "/keys")
        assert "不可用" in _notices(app)


class TestReplaceModelStack:
    async def test_failure_keeps_old_stack(self, tmp_path: Path) -> None:
        root = _stack_root(tmp_path)
        old_stack = root.model
        assert isinstance(old_stack, ModelStack)

        def boom(config: Config) -> ModelStack:
            raise RuntimeError("build failed")

        import meteor.app.model_wiring as wiring

        original = wiring.build_model_stack
        wiring.build_model_stack = boom  # type: ignore[assignment]
        try:
            with pytest.raises(RuntimeError):
                await replace_model_stack(root, Config(api_key="x"))
        finally:
            wiring.build_model_stack = original  # type: ignore[assignment]
        assert root.model is old_stack
        await old_stack.aclose()

    async def test_custom_provider_untouched(self, tmp_path: Path) -> None:
        provider = ScriptedProvider({})
        root = _root(provider, tmp_path)
        stack = await replace_model_stack(root, Config(api_key="sk-new", model="m-new"))
        assert root.model is stack
        assert root.spec.model == "m-new" or root.spec.model == "deepseek-chat"
        await stack.aclose()
