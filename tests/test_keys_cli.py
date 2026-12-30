"""``meteor keys`` 子命令与 ``--profile`` 启动路径的测试（ADR-0027）。

全部用 ``METEOR_KEY_BACKEND=file`` + 临时 ``METEOR_KEYS_PATH``（conftest 已隔离），
绝不触碰真实系统钥匙串。
"""

from __future__ import annotations

import io
import os
from pathlib import Path
from typing import cast

import pytest

from meteor.app.cli import async_main
from meteor.app.keys_cli import run_keys_cli
from meteor.credentials import KeysStore


def _store(tmp_path: Path) -> KeysStore:
    return KeysStore(tmp_path / "keys.toml", env={"METEOR_KEY_BACKEND": "file"})


class TestKeysCli:
    def test_list_empty(self, tmp_path: Path) -> None:
        out = io.StringIO()
        err = io.StringIO()
        code = run_keys_cli(["list"], stdout=out, stderr=err, store=_store(tmp_path))
        assert code == 0
        assert "还没有配置档案" in out.getvalue()

    def test_set_from_stdin_and_list_hides_secret(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        out = io.StringIO()
        err = io.StringIO()
        code = run_keys_cli(
            ["set", "work", "--base-url", "https://api.example/v1", "--model", "m1", "--from-stdin"],
            stdout=out,
            stderr=err,
            store=store,
            stdin=io.StringIO("sk-work-secret\n"),
        )
        assert code == 0
        assert "sk-work-secret" not in out.getvalue()
        assert "已保存配置档案 work" in out.getvalue()
        assert "当前 active 配置档案：work" in out.getvalue()

        out2 = io.StringIO()
        code = run_keys_cli(["list"], stdout=out2, stderr=io.StringIO(), store=store)
        assert code == 0
        text = out2.getvalue()
        assert "sk-work-secret" not in text
        assert "* work" in text
        assert "https://api.example/v1" in text
        assert "m1" in text

    def test_set_requires_stdin_when_not_tty(self, tmp_path: Path) -> None:
        out = io.StringIO()
        err = io.StringIO()
        code = run_keys_cli(
            ["set", "work"],
            stdout=out,
            stderr=err,
            store=_store(tmp_path),
            stdin=io.StringIO(""),
        )
        assert code == 2
        assert "from-stdin" in err.getvalue()

    def test_set_empty_secret_rejected(self, tmp_path: Path) -> None:
        err = io.StringIO()
        code = run_keys_cli(
            ["set", "work", "--from-stdin"],
            stdout=io.StringIO(),
            stderr=err,
            store=_store(tmp_path),
            stdin=io.StringIO("\n"),
        )
        assert code == 2
        assert "不能为空" in err.getvalue()

    def test_use_switches_active(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set_profile("a", "sk-a", storage="file")
        store.set_profile("b", "sk-b", storage="file")
        out = io.StringIO()
        code = run_keys_cli(["use", "b"], stdout=out, stderr=io.StringIO(), store=store)
        assert code == 0
        assert "b" in out.getvalue()
        assert store.active == "b"

    def test_use_unknown_returns_2(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set_profile("a", "sk-a", storage="file")
        err = io.StringIO()
        code = run_keys_cli(["use", "nope"], stdout=io.StringIO(), stderr=err, store=store)
        assert code == 2
        assert "不存在" in err.getvalue()
        assert "a" in err.getvalue()

    def test_remove_requires_yes_or_confirmation(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set_profile("a", "sk-a", storage="file")
        store.set_profile("b", "sk-b", storage="file")
        # 交互输入 n → 取消，档案保留
        out = io.StringIO()
        code = run_keys_cli(
            ["remove", "a"],
            stdout=out,
            stderr=io.StringIO(),
            store=store,
            stdin=io.StringIO("n\n"),
        )
        assert code == 0
        assert "已取消" in out.getvalue()
        assert store.has_profile("a")

        # 非交互且未给 --yes → 退出码 2，提示加 --yes
        err = io.StringIO()
        code = run_keys_cli(
            ["remove", "a"], stdout=io.StringIO(), stderr=err, store=store
        )
        assert code == 2
        assert "--yes" in err.getvalue()
        assert store.has_profile("a")

        # 交互输入 y → 删除
        out2 = io.StringIO()
        code = run_keys_cli(
            ["remove", "a"],
            stdout=out2,
            stderr=io.StringIO(),
            store=store,
            stdin=io.StringIO("y\n"),
        )
        assert code == 0
        assert not store.has_profile("a")
        assert store.active == "b"

        # --yes 跳过确认
        out3 = io.StringIO()
        code = run_keys_cli(
            ["remove", "b", "--yes"], stdout=out3, stderr=io.StringIO(), store=store
        )
        assert code == 0
        assert not store.has_profile("b")

    async def test_async_main_routes_keys_subcommand(self, tmp_path: Path) -> None:
        out = io.StringIO()
        err = io.StringIO()
        code = await async_main(["keys", "list"], stdout=out, stderr=err)
        assert code == 0
        # conftest 隔离的 METEOR_KEYS_PATH 下没有档案
        assert "还没有配置档案" in out.getvalue()


class TestProfileStartup:
    async def test_profile_from_keys_file_is_used_for_api_key(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """active 档案的密钥经启动路径进入配置；不碰环境变量也能通过"缺少 Key"检查。"""
        store = _store(tmp_path)
        store.set_profile(
            "work",
            "sk-profile-secret",
            base_url="https://api.example/v1",
            model="m-profile",
            storage="file",
        )
        monkeypatch.setenv("METEOR_KEYS_PATH", str(tmp_path / "keys.toml"))
        monkeypatch.setenv("METEOR_KEY_BACKEND", "file")
        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
        monkeypatch.delenv("METEOR_API_KEY", raising=False)
        monkeypatch.delenv("METEOR_PROFILE", raising=False)

        captured: dict[str, object] = {}

        async def fake_run_tui(agent: object, **kwargs: object) -> int:
            captured["config"] = kwargs.get("config")
            captured["base_config"] = kwargs.get("base_config")
            captured["keys"] = kwargs.get("keys")
            return 0

        monkeypatch.setattr("meteor.app.cli.run_tui", fake_run_tui)
        monkeypatch.setattr("meteor.app.cli.require_tty", lambda: None)

        out = io.StringIO()
        err = io.StringIO()
        code = await async_main(
            ["--config", str(tmp_path / "missing-but-not-passed.toml")],
            stdout=out,
            stderr=err,
        )
        # 配置路径不存在时 --config 要求文件存在，走早退；这里不传 --config 重来一次
        assert code == 2

        code = await async_main([], stdout=out, stderr=err)
        assert code == 0, err.getvalue()
        config = captured["config"]
        assert getattr(config, "api_key") == "sk-profile-secret"
        assert getattr(config, "base_url") == "https://api.example/v1"
        assert getattr(config, "model") == "m-profile"
        assert getattr(config, "profile") == "work"
        assert getattr(config, "api_key_source") == "profile"
        assert captured["keys"] is not None

    async def test_profile_flag_overrides_active(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = _store(tmp_path)
        store.set_profile("a", "sk-a", model="model-a", storage="file")
        store.set_profile("b", "sk-b", model="model-b", storage="file")
        monkeypatch.setenv("METEOR_KEYS_PATH", str(tmp_path / "keys.toml"))
        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
        monkeypatch.delenv("METEOR_API_KEY", raising=False)

        captured: dict[str, object] = {}

        async def fake_run_tui(agent: object, **kwargs: object) -> int:
            captured["config"] = kwargs.get("config")
            return 0

        monkeypatch.setattr("meteor.app.cli.run_tui", fake_run_tui)
        monkeypatch.setattr("meteor.app.cli.require_tty", lambda: None)

        code = await async_main(["--profile", "b"], stdout=io.StringIO(), stderr=io.StringIO())
        assert code == 0
        config = captured["config"]
        assert getattr(config, "api_key") == "sk-b"
        assert getattr(config, "model") == "model-b"
        assert getattr(config, "profile") == "b"
        # --profile 不改 active
        assert store.active == "a"

    async def test_unknown_profile_exits_2(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("METEOR_KEYS_PATH", str(tmp_path / "keys.toml"))
        err = io.StringIO()
        code = await async_main(["--profile", "nope"], stdout=io.StringIO(), stderr=err)
        assert code == 2
        assert "nope" in err.getvalue()

    async def test_list_sessions_does_not_read_keys_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """早退路径不解析密钥：即使 keys.toml 损坏，--list-sessions 也能正常工作。"""
        keys_path = tmp_path / "keys.toml"
        keys_path.write_text("version = [broken\n", encoding="utf-8")
        os.chmod(keys_path, 0o600)
        monkeypatch.setenv("METEOR_KEYS_PATH", str(keys_path))
        out = io.StringIO()
        err = io.StringIO()
        code = await async_main(["--list-sessions"], stdout=out, stderr=err)
        assert code == 0, err.getvalue()

    async def test_plaintext_config_key_warning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text('api_key = "sk-from-toml"\n', encoding="utf-8")
        monkeypatch.setenv("METEOR_KEYS_PATH", str(tmp_path / "keys.toml"))
        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
        monkeypatch.delenv("METEOR_API_KEY", raising=False)

        notices_seen: list[str] = []

        async def fake_run_tui(agent: object, **kwargs: object) -> int:
            notices_seen.extend(cast(tuple[str, ...], kwargs.get("notices", ())))
            return 0

        monkeypatch.setattr("meteor.app.cli.run_tui", fake_run_tui)
        monkeypatch.setattr("meteor.app.cli.require_tty", lambda: None)
        code = await async_main(["--config", str(cfg_path)], stdout=io.StringIO(), stderr=io.StringIO())
        assert code == 0
        assert any("明文 api_key 已不推荐" in line for line in notices_seen)
        assert not any("sk-from-toml" in line for line in notices_seen)

    async def test_explicit_env_key_does_not_read_keys_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """显式给了环境变量 Key 时，根本不读 keys.toml（损坏也不影响启动）。"""
        keys_path = tmp_path / "keys.toml"
        keys_path.write_text("version = [broken\n", encoding="utf-8")
        os.chmod(keys_path, 0o600)
        monkeypatch.setenv("METEOR_KEYS_PATH", str(keys_path))
        monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-env-key")
        monkeypatch.delenv("METEOR_PROFILE", raising=False)
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text("", encoding="utf-8")
        captured: dict[str, object] = {}

        async def fake_run_tui(agent: object, **kwargs: object) -> int:
            captured["config"] = kwargs.get("config")
            return 0

        monkeypatch.setattr("meteor.app.cli.run_tui", fake_run_tui)
        monkeypatch.setattr("meteor.app.cli.require_tty", lambda: None)
        code = await async_main(
            ["--config", str(cfg_path)], stdout=io.StringIO(), stderr=io.StringIO()
        )
        assert code == 0
        assert getattr(captured["config"], "api_key") == "sk-env-key"
        assert getattr(captured["config"], "api_key_source") == "env"

    async def test_cli_api_key_warning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text("", encoding="utf-8")
        monkeypatch.setenv("METEOR_KEYS_PATH", str(tmp_path / "keys.toml"))
        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
        monkeypatch.delenv("METEOR_API_KEY", raising=False)
        notices_seen: list[str] = []

        async def fake_run_tui(agent: object, **kwargs: object) -> int:
            notices_seen.extend(cast(tuple[str, ...], kwargs.get("notices", ())))
            return 0

        monkeypatch.setattr("meteor.app.cli.run_tui", fake_run_tui)
        monkeypatch.setattr("meteor.app.cli.require_tty", lambda: None)
        code = await async_main(
            ["--config", str(cfg_path), "--api-key", "sk-cli-secret"],
            stdout=io.StringIO(),
            stderr=io.StringIO(),
        )
        assert code == 0
        assert any("进程列表" in line for line in notices_seen)
        assert not any("sk-cli-secret" in line for line in notices_seen)
