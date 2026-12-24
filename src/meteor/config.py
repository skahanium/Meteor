"""极简配置加载（标准库 tomllib + 环境变量 + CLI 覆盖）。

优先级从高到低：
1. CLI 参数覆盖（``overrides``）
2. 环境变量（``METEOR_API_KEY`` / ``DEEPSEEK_API_KEY``、``METEOR_BASE_URL``、
   ``METEOR_MODEL``、``METEOR_MAX_STEPS``、``METEOR_TIMEOUT``、``METEOR_HARNESS_ROLE``）
3. 配置文件（默认 ``~/.config/meteor/config.toml``，不存在时静默跳过）
4. 默认值（DeepSeek Chat Completions 端点 ``https://api.deepseek.com/v1``、``deepseek-chat``）
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from meteor.model.chat_completions import HarnessRoleMode

__all__ = [
    "DEFAULT_BASE_URL",
    "DEFAULT_MODEL",
    "DEFAULT_MAX_STEPS",
    "DEFAULT_TIMEOUT",
    "DEFAULT_CONFIG_PATH",
    "Config",
    "load_config",
]

DEFAULT_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_MODEL = "deepseek-chat"
DEFAULT_MAX_STEPS = 30
DEFAULT_TIMEOUT = 60.0
DEFAULT_CONFIG_PATH = Path.home() / ".config" / "meteor" / "config.toml"


@dataclass(frozen=True)
class Config:
    """运行 Meteor 所需的最小配置集合（只放真正会变的维度）。"""

    api_key: str = ""
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    workspace: Path = Path(".")
    max_steps: int = DEFAULT_MAX_STEPS
    timeout: float = DEFAULT_TIMEOUT
    harness_role: HarnessRoleMode = "user_prefix"
    #: 工具输出总上限（字符）。``None`` = 按输出类型自动分档（M4-6 默认）；
    #: 显式配置正整数则覆盖分档，保留给需要统一上限的场景。
    max_output_chars: int | None = None


def _load_toml(path: Path, *, required: bool) -> dict[str, Any]:
    if not path.exists():
        if required:
            raise FileNotFoundError(f"配置文件不存在：{path}")
        return {}
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"配置文件顶层必须是表：{path}")
    return raw


def _pick_harness_role(value: Any) -> HarnessRoleMode:
    if value in ("user_prefix", "developer"):
        return value
    raise ValueError(f"不支持的 harness_role：{value!r}（可选：'user_prefix'、'developer'）")


def load_config(
    *,
    overrides: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    config_path: Path | None = None,
) -> Config:
    """按 CLI > 环境变量 > TOML 配置文件 > 默认值 的顺序加载配置。"""
    environ = os.environ if env is None else env
    file_cfg = _load_toml(
        config_path if config_path is not None else DEFAULT_CONFIG_PATH,
        required=(config_path is not None),
    )
    cli = dict(overrides) if overrides else {}

    def _first(*candidates: Any, default: Any) -> Any:
        for item in candidates:
            if item is not None and item != "":
                return item
        return default

    api_key = str(
        _first(
            cli.get("api_key"),
            environ.get("METEOR_API_KEY"),
            environ.get("DEEPSEEK_API_KEY"),
            file_cfg.get("api_key"),
            default="",
        )
    )
    base_url = str(
        _first(
            cli.get("base_url"),
            environ.get("METEOR_BASE_URL"),
            file_cfg.get("base_url"),
            default=DEFAULT_BASE_URL,
        )
    ).rstrip("/")
    model = str(
        _first(
            cli.get("model"),
            environ.get("METEOR_MODEL"),
            file_cfg.get("model"),
            default=DEFAULT_MODEL,
        )
    )

    workspace_raw = _first(
        cli.get("workspace"),
        environ.get("METEOR_WORKSPACE"),
        file_cfg.get("workspace"),
        default=".",
    )
    workspace = Path(workspace_raw).expanduser().resolve()

    max_steps = int(
        _first(
            cli.get("max_steps"),
            environ.get("METEOR_MAX_STEPS"),
            file_cfg.get("max_steps"),
            default=DEFAULT_MAX_STEPS,
        )
    )
    if max_steps <= 0:
        raise ValueError(f"max_steps 必须大于 0，实际为 {max_steps}")

    timeout = float(
        _first(
            cli.get("timeout"),
            environ.get("METEOR_TIMEOUT"),
            file_cfg.get("timeout"),
            default=DEFAULT_TIMEOUT,
        )
    )
    if timeout <= 0:
        raise ValueError(f"timeout 必须大于 0，实际为 {timeout}")

    harness_role = _pick_harness_role(
        _first(
            cli.get("harness_role"),
            environ.get("METEOR_HARNESS_ROLE"),
            file_cfg.get("harness_role"),
            default="user_prefix",
        )
    )

    raw_max_output = _first(
        cli.get("max_output_chars"),
        file_cfg.get("max_output_chars"),
        default=None,
    )
    max_output_chars: int | None
    if raw_max_output is None:
        max_output_chars = None
    else:
        max_output_chars = int(raw_max_output)
        if max_output_chars <= 0:
            raise ValueError(f"max_output_chars 必须大于 0，实际为 {max_output_chars}")

    return Config(
        api_key=api_key,
        base_url=base_url,
        model=model,
        workspace=workspace,
        max_steps=max_steps,
        timeout=timeout,
        harness_role=harness_role,
        max_output_chars=max_output_chars,
    )
