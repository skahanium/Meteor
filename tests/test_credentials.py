"""API Key 与配置档案存储（``meteor.credentials``）的单元测试（ADR-0027）。

纪律：**绝不触碰真实系统钥匙串**——钥匙串行为一律用注入的假后端；文件行为用
``tmp_path`` 下的独立 ``keys.toml``。
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from meteor.config import Config, apply_profile
from meteor.permission.paths import is_within
from meteor.types import AgentSpec, Boundary
from meteor.credentials import (
    BackendError,
    CredentialsError,
    KeysStore,
    ProfileSettings,
    SecretBackend,
    default_keys_path,
    fingerprint_secret,
    validate_profile_name,
    validate_secret,
)


class FakeKeyring(SecretBackend):
    """内存假钥匙串后端（记录调用；可切换为"不可用"）。"""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.items: dict[str, str] = {}
        self.calls: list[tuple[str, str]] = []

    def _maybe_fail(self) -> None:
        if self.fail:
            raise BackendError("假钥匙串不可用")

    def set_secret(self, account: str, secret: str) -> None:
        self.calls.append(("set", account))
        self._maybe_fail()
        self.items[account] = secret

    def get_secret(self, account: str) -> str | None:
        self.calls.append(("get", account))
        self._maybe_fail()
        return self.items.get(account)

    def delete_secret(self, account: str) -> None:
        self.calls.append(("delete", account))
        self._maybe_fail()
        self.items.pop(account, None)


def _store(tmp_path: Path, backend: FakeKeyring | None = None, env: dict[str, str] | None = None) -> KeysStore:
    return KeysStore(
        tmp_path / "keys.toml",
        backend=backend if backend is not None else FakeKeyring(),
        env={} if env is None else env,
    )


class TestValidation:
    def test_profile_name_accepts_safe_names(self) -> None:
        for name in ("work", "my-key_2", "A.b", "x" * 64):
            assert validate_profile_name(name) == name.strip()

    @pytest.mark.parametrize(
        "name",
        ["", " ", "-bad", ".hidden", "a b", "a/b", "a\\b", "../x", "名字", "x" * 65, "a:b"],
    )
    def test_profile_name_rejects_unsafe(self, name: str) -> None:
        with pytest.raises(CredentialsError):
            validate_profile_name(name)

    def test_secret_strips_and_rejects_blank_whitespace_control(self) -> None:
        assert validate_secret("  sk-abc  ") == "sk-abc"
        for bad in ("", "   ", "sk abc", "sk\nabc", "sk\tx", "sk\x00x", "sk\x7fx"):
            with pytest.raises(CredentialsError) as exc_info:
                validate_secret(bad)
            assert "sk" not in str(exc_info.value).replace("sk-abc", "") or "不能" in str(
                exc_info.value
            )

    def test_fingerprint_is_short_hex_and_not_the_secret(self) -> None:
        secret = "sk-super-secret-value"
        fp = fingerprint_secret(secret)
        assert len(fp) == 8
        assert secret not in fp
        assert fp != secret


class TestProfileLifecycle:
    def test_first_profile_becomes_active_and_secret_stays_in_keyring(self, tmp_path: Path) -> None:
        backend = FakeKeyring()
        store = _store(tmp_path, backend)
        result = store.set_profile("work", "sk-work-1", base_url="https://api.example/v1/")
        assert result.profile.name == "work"
        assert result.profile.storage == "keyring"
        assert result.profile.base_url == "https://api.example/v1"
        assert result.profile.fingerprint == fingerprint_secret("sk-work-1")
        assert store.active == "work"
        assert store.get_secret("work") == "sk-work-1"
        # 元信息文件里没有密钥，只有指纹
        text = (tmp_path / "keys.toml").read_text(encoding="utf-8")
        assert "sk-work-1" not in text
        assert fingerprint_secret("sk-work-1") in text
        assert backend.items == {"api_key:work": "sk-work-1"}
        # 文件权限 0600
        assert stat.S_IMODE(os.stat(tmp_path / "keys.toml").st_mode) == 0o600

    def test_second_profile_does_not_steal_active_unless_requested(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set_profile("one", "sk-1")
        store.set_profile("two", "sk-2", model="deepseek-reasoner")
        assert store.active == "one"
        store.set_profile("three", "sk-3", activate=True)
        assert store.active == "three"
        store.set_active("two")
        assert store.active == "two"
        assert [p.name for p in store.list_profiles()] == ["one", "two", "three"]

    def test_update_preserves_unspecified_fields(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set_profile(
            "work", "sk-old", base_url="https://api.example/v1", model="m1"
        )
        result = store.set_profile("work", "sk-new")
        assert result.profile.base_url == "https://api.example/v1"
        assert result.profile.model == "m1"
        assert store.get_secret("work") == "sk-new"
        assert result.profile.fingerprint == fingerprint_secret("sk-new")

    def test_remove_updates_active_and_secret(self, tmp_path: Path) -> None:
        backend = FakeKeyring()
        store = _store(tmp_path, backend)
        store.set_profile("a", "sk-a")
        store.set_profile("b", "sk-b")
        result = store.remove_profile("a")
        assert result.name == "a"
        assert store.active == "b"
        assert backend.items == {"api_key:b": "sk-b"}
        assert not store.has_profile("a")
        with pytest.raises(CredentialsError):
            store.get_secret("a")

    def test_use_unknown_profile_lists_available(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set_profile("work", "sk-w")
        with pytest.raises(CredentialsError) as exc_info:
            store.set_active("nope")
        assert "work" in str(exc_info.value)


class TestStorageSelection:
    def test_auto_falls_back_to_file_when_keyring_unavailable(self, tmp_path: Path) -> None:
        backend = FakeKeyring(fail=True)
        store = _store(tmp_path, backend)
        result = store.set_profile("local", "sk-local")
        assert result.profile.storage == "file"
        assert "钥匙串不可用" in result.fallback_reason or "假钥匙串" in result.fallback_reason
        assert store.get_secret("local") == "sk-local"
        text = (tmp_path / "keys.toml").read_text(encoding="utf-8")
        assert "sk-local" in text
        assert stat.S_IMODE(os.stat(tmp_path / "keys.toml").st_mode) == 0o600

    def test_explicit_keyring_failure_does_not_fall_back(self, tmp_path: Path) -> None:
        backend = FakeKeyring(fail=True)
        store = _store(tmp_path, backend)
        with pytest.raises(BackendError):
            store.set_profile("local", "sk-local", storage="keyring")
        assert not (tmp_path / "keys.toml").exists()

    def test_file_storage_never_touches_keyring(self, tmp_path: Path) -> None:
        backend = FakeKeyring()
        store = _store(tmp_path, backend)
        result = store.set_profile("local", "sk-local", storage="file")
        assert result.profile.storage == "file"
        assert backend.calls == []
        assert store.get_secret("local") == "sk-local"

    def test_env_override_file_avoids_keyring(self, tmp_path: Path) -> None:
        backend = FakeKeyring()
        store = _store(tmp_path, backend, env={"METEOR_KEY_BACKEND": "file"})
        result = store.set_profile("local", "sk-local")
        assert result.profile.storage == "file"
        assert backend.calls == []

    def test_switching_storage_from_keyring_to_file_cleans_old_entry(self, tmp_path: Path) -> None:
        backend = FakeKeyring()
        store = _store(tmp_path, backend)
        store.set_profile("work", "sk-1")
        assert "api_key:work" in backend.items
        store.set_profile("work", "sk-2", storage="file")
        assert "api_key:work" not in backend.items
        assert store.get_secret("work") == "sk-2"


class TestFileSafety:
    def test_wide_permissions_refuse_to_read(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set_profile("work", "sk-1", storage="file")
        path = tmp_path / "keys.toml"
        os.chmod(path, 0o644)
        with pytest.raises(CredentialsError) as exc_info:
            store.list_profiles()
        message = str(exc_info.value)
        assert "chmod 600" in message
        assert "sk-1" not in message

    def test_symlink_refused_on_read_and_write(self, tmp_path: Path) -> None:
        real = tmp_path / "real.toml"
        real.write_text("version = 1\n", encoding="utf-8")
        os.chmod(real, 0o600)
        link = tmp_path / "keys.toml"
        link.symlink_to(real)
        store = _store(tmp_path)
        with pytest.raises(CredentialsError):
            store.list_profiles()
        with pytest.raises(CredentialsError):
            store.set_profile("work", "sk-1", storage="file")
        assert real.read_text(encoding="utf-8") == "version = 1\n"

    def test_symlinked_parent_directory_refused(self, tmp_path: Path) -> None:
        real_dir = tmp_path / "real"
        real_dir.mkdir()
        link_dir = tmp_path / "link"
        link_dir.symlink_to(real_dir)
        store = KeysStore(
            link_dir / "keys.toml", backend=FakeKeyring(), env={"METEOR_KEY_BACKEND": "file"}
        )
        with pytest.raises(CredentialsError) as exc_info:
            store.set_profile("work", "sk-1", storage="file")
        assert "符号链接" in str(exc_info.value)
        assert not (real_dir / "keys.toml").exists()

    def test_malformed_toml_reports_without_secret(self, tmp_path: Path) -> None:
        path = tmp_path / "keys.toml"
        path.write_text("version = [broken\n", encoding="utf-8")
        os.chmod(path, 0o600)
        store = _store(tmp_path)
        with pytest.raises(CredentialsError) as exc_info:
            store.list_profiles()
        assert "不是合法 TOML" in str(exc_info.value)

    def test_atomic_write_leaves_no_temp_files(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set_profile("work", "sk-1", storage="file")
        store.set_profile("work", "sk-2", storage="file")
        leftovers = [p.name for p in tmp_path.iterdir() if p.name.startswith(".keys.")]
        assert leftovers == []

    def test_custom_path_via_env(self, tmp_path: Path) -> None:
        target = tmp_path / "custom" / "keys.toml"
        assert default_keys_path(env={"METEOR_KEYS_PATH": str(target)}) == target
        store = KeysStore(env={"METEOR_KEYS_PATH": str(target)}, backend=FakeKeyring())
        store.set_profile("work", "sk-1", storage="file")
        assert target.exists()


class TestSecretLeakage:
    def test_repr_of_config_and_settings_hide_secret(self) -> None:
        secret = "sk-very-secret-value"
        settings = ProfileSettings(name="work", api_key=secret, base_url="https://x/v1")
        config = Config(api_key=secret)
        assert secret not in repr(settings)
        assert secret not in repr(config)
        assert "api_key=" not in repr(config)

    def test_errors_never_contain_secret(self, tmp_path: Path) -> None:
        backend = FakeKeyring(fail=True)
        store = _store(tmp_path, backend)
        with pytest.raises(CredentialsError) as exc_info:
            store.set_profile("work", "sk-secret-xyz", storage="keyring")
        assert "sk-secret-xyz" not in str(exc_info.value)

    def test_missing_secret_message_does_not_leak(self, tmp_path: Path) -> None:
        backend = FakeKeyring()
        store = _store(tmp_path, backend)
        store.set_profile("work", "sk-secret-xyz")
        backend.items.clear()
        with pytest.raises(CredentialsError) as exc_info:
            store.get_secret("work")
        assert "sk-secret-xyz" not in str(exc_info.value)


class TestConfigIntegration:
    def test_apply_profile_overrides_only_explicit_fields(self) -> None:
        base = Config(
            api_key="",
            base_url="https://default/v1",
            model="default-model",
            max_steps=7,
        )
        settings = ProfileSettings(
            name="work", api_key="sk-w", base_url="https://work/v1/", model=None
        )
        merged = apply_profile(base, settings)
        assert merged.api_key == "sk-w"
        assert merged.api_key_source == "profile"
        assert merged.base_url == "https://work/v1"
        assert merged.model == "default-model"
        assert merged.max_steps == 7
        assert merged.profile == "work"

    def test_load_config_profile_precedence(self, tmp_path: Path) -> None:
        from meteor.config import load_config

        empty = tmp_path / "empty.toml"
        empty.write_text('base_url = "https://toml/v1"\nmodel = "toml-model"\n', encoding="utf-8")
        settings = ProfileSettings(
            name="work", api_key="sk-profile", base_url="https://profile/v1", model="profile-model"
        )
        cfg = load_config(env={}, config_path=empty, profile=settings)
        assert cfg.api_key == "sk-profile"
        assert cfg.api_key_source == "profile"
        assert cfg.base_url == "https://profile/v1"
        assert cfg.model == "profile-model"
        assert cfg.profile == "work"

        # 环境变量与 CLI 仍然优先于档案
        cfg_env = load_config(
            env={"DEEPSEEK_API_KEY": "sk-env", "METEOR_BASE_URL": "https://env/v1"},
            config_path=empty,
            profile=settings,
        )
        assert cfg_env.api_key == "sk-env"
        assert cfg_env.api_key_source == "env"
        assert cfg_env.base_url == "https://env/v1"

        cfg_cli = load_config(
            overrides={"api_key": "sk-cli", "model": "cli-model"},
            env={"DEEPSEEK_API_KEY": "sk-env"},
            config_path=empty,
            profile=settings,
        )
        assert cfg_cli.api_key == "sk-cli"
        assert cfg_cli.api_key_source == "cli"
        assert cfg_cli.model == "cli-model"


class TestMacSecurityBackend:
    def test_argv_trusts_interpreter_and_never_contains_secret(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """macOS 后端：argv 带 -T <解释器>，密钥走 pty 输入、不进 argv。"""
        from meteor.credentials import SecurityCliBackend

        backend = SecurityCliBackend()
        seen: list[list[str]] = []

        def fake_run(args: list[str]) -> Any:
            seen.append(list(args))
            class _Result:
                returncode = 44
                stdout = ""
                stderr = ""
            return _Result()

        def fake_pty(argv: list[str], secret: str) -> None:
            seen.append(list(argv))
            assert secret == "sk-mac-secret"

        monkeypatch.setattr(backend, "_run", fake_run)
        monkeypatch.setattr(backend, "_add_via_pty", fake_pty)
        backend.set_secret("api_key:work", "sk-mac-secret")
        add_argv = next(argv for argv in seen if "add-generic-password" in argv)
        assert "-T" in add_argv
        assert sys.executable in add_argv
        assert "/usr/bin/security" in add_argv
        for argv in seen:
            assert "sk-mac-secret" not in " ".join(argv)
        # 先删旧条目（幂等）再添加
        assert seen[0][0] == "delete-generic-password"


class TestConstitutionalProtection:
    def test_default_keys_path_is_constitutional(self) -> None:
        from meteor.permission.engine import CONSTITUTIONAL_TARGETS
        from meteor.permission.paths import is_within

        keys_path = Path.home() / ".config" / "meteor" / "keys.toml"
        assert any(is_within(keys_path, target) for target, _ in CONSTITUTIONAL_TARGETS)

    def test_engine_denies_read_and_write_of_keys_file(self, tmp_path: Path) -> None:
        from meteor.permission import PermissionEngine, RuleSet
        from meteor.permission.engine import AccessRequest

        ws = tmp_path / "ws"
        ws.mkdir()
        engine = PermissionEngine(boundary=Boundary(workspace=ws), rules=RuleSet())
        target = Path.home() / ".config" / "meteor" / "keys.toml"
        for action in ("read", "write"):
            decision = engine.decide(AccessRequest("read_file", action, paths=(str(target),)))
            assert decision.verdict == "deny"
            assert "宪法层" in decision.reason

    def test_wire_permissions_protects_custom_keys_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from meteor.agent.handle import AgentHandle
        from meteor.app.permissions import wire_permissions
        from meteor.permission import PermissionEngine
        from meteor.permission.engine import AccessRequest
        from meteor.tools import create_builtin_registry

        custom = tmp_path / "custom" / "keys.toml"
        monkeypatch.setenv("METEOR_KEYS_PATH", str(custom))
        ws = tmp_path / "ws"
        ws.mkdir()
        agent = AgentHandle(
            id="root",
            spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=ws)),
            model=None,  # pyright: ignore[reportArgumentType]
            tools=create_builtin_registry(),
        )
        wire_permissions(agent, rules_path=tmp_path / "none.toml", workspace=ws)
        assert isinstance(agent.engine, PermissionEngine)
        targets = {path for path, _ in agent.engine.constitutional_extra}
        assert custom in targets
        decision = agent.engine.decide(AccessRequest("read_file", "read", paths=(str(custom),)))
        assert decision.verdict == "deny"

    def test_sandbox_policy_denies_keys_file(self) -> None:
        from meteor.sandbox.policy import constitutional_roots

        roots = constitutional_roots()
        keys_path = Path.home() / ".config" / "meteor" / "keys.toml"
        assert any(is_within(keys_path, root) for root in roots)

