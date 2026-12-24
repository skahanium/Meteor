"""配置加载（meteor.config）的单元测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from meteor.config import DEFAULT_BASE_URL, DEFAULT_MODEL, load_config


class TestLoadConfig:
    def test_defaults_when_no_file_or_env(self, tmp_path: Path) -> None:
        # 显式传入空 TOML，避免受本机 ~/.config/meteor/config.toml 影响
        empty_toml = tmp_path / "empty.toml"
        empty_toml.write_text("", encoding="utf-8")
        cfg = load_config(env={}, config_path=empty_toml)
        assert cfg.base_url == DEFAULT_BASE_URL
        assert cfg.model == DEFAULT_MODEL
        assert cfg.api_key == ""
        assert cfg.max_steps == 30
        assert cfg.harness_role == "user_prefix"
        assert cfg.max_output_chars is None, "默认自动分档（M4-6），不传统一上限"

    def test_max_output_chars_can_override_tiers(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty.toml"
        empty.write_text("", encoding="utf-8")
        cfg = load_config(
            overrides={"max_output_chars": 500}, env={}, config_path=empty
        )
        assert cfg.max_output_chars == 500

    def test_precedence_cli_over_env_over_toml(self, tmp_path: Path) -> None:
        toml_file = tmp_path / "config.toml"
        toml_file.write_text(
            "\n".join(
                [
                    'api_key = "from-toml"',
                    'base_url = "https://toml.example/v1/"',
                    'model = "toml-model"',
                    "max_steps = 10",
                    'harness_role = "developer"',
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        # 仅 TOML
        cfg_toml = load_config(env={}, config_path=toml_file)
        assert cfg_toml.api_key == "from-toml"
        assert cfg_toml.base_url == "https://toml.example/v1"
        assert cfg_toml.model == "toml-model"
        assert cfg_toml.max_steps == 10
        assert cfg_toml.harness_role == "developer"

        # 环境变量覆盖 TOML（METEOR_API_KEY 优先于 DEEPSEEK_API_KEY）
        cfg_env = load_config(
            env={
                "DEEPSEEK_API_KEY": "from-deepseek-env",
                "METEOR_API_KEY": "from-meteor-env",
                "METEOR_MODEL": "deepseek-reasoner",
                "METEOR_MAX_STEPS": "25",
            },
            config_path=toml_file,
        )
        assert cfg_env.api_key == "from-meteor-env"
        assert cfg_env.model == "deepseek-reasoner"
        assert cfg_env.max_steps == 25

        # CLI 覆盖环境变量
        cfg_cli = load_config(
            overrides={"model": "cli-model", "max_steps": 5, "workspace": str(tmp_path)},
            env={"DEEPSEEK_API_KEY": "from-deepseek-env", "METEOR_MODEL": "env-model"},
            config_path=toml_file,
        )
        assert cfg_cli.api_key == "from-deepseek-env"
        assert cfg_cli.model == "cli-model"
        assert cfg_cli.max_steps == 5
        assert cfg_cli.workspace == tmp_path.resolve()

    def test_validation_errors(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            load_config(env={}, config_path=tmp_path / "missing.toml")

        empty = tmp_path / "empty.toml"
        empty.write_text("", encoding="utf-8")

        with pytest.raises(ValueError, match="max_steps"):
            load_config(overrides={"max_steps": 0}, env={}, config_path=empty)
        with pytest.raises(ValueError, match="timeout"):
            load_config(overrides={"timeout": -1}, env={}, config_path=empty)
        with pytest.raises(ValueError, match="harness_role"):
            load_config(overrides={"harness_role": "invalid"}, env={}, config_path=empty)
        with pytest.raises(ValueError, match="max_output_chars"):
            load_config(overrides={"max_output_chars": 0}, env={}, config_path=empty)
