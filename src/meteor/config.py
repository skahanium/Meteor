"""极简配置加载（标准库 tomllib + 环境变量 + CLI 覆盖）。

优先级从高到低：
1. CLI 参数覆盖（``overrides``）
2. 环境变量（``METEOR_API_KEY`` / ``DEEPSEEK_API_KEY``、``METEOR_BASE_URL``、
   ``METEOR_MODEL``、``METEOR_MAX_STEPS``、``METEOR_MAX_TOKENS``、``METEOR_MAX_COST``、
   ``METEOR_TIMEOUT``、``METEOR_HARNESS_ROLE``、
   ``METEOR_RETRY_MAX_ATTEMPTS``、``METEOR_RETRY_BASE_DELAY``、``METEOR_FALLBACK_MODELS``）
3. 配置文件（默认 ``~/.config/meteor/config.toml``，不存在时静默跳过）
4. 默认值（DeepSeek Chat Completions 端点 ``https://api.deepseek.com/v1``、``deepseek-chat``）

价目表在 ``config.toml`` 的 ``[pricing]`` 表（``input`` / ``cached`` /
``cache_creation`` / ``output``，**单位是每百万 token**）；缺省全空 = 不算成本。
"""

from __future__ import annotations

import math
import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from meteor.model.chat_completions import HarnessRoleMode
from meteor.types import PriceTable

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
    #: 模型调用最大尝试次数（含第一次；``1`` 表示关闭重试，M5-3）。
    retry_max_attempts: int = 3
    #: 重试指数退避的基础秒数（M5-3，**拍的，待实测调整**）。
    retry_base_delay: float = 0.5
    #: 显式配置的备用模型名（按顺序降级；空元组 = 不降级，M5-4）。
    fallback_models: tuple[str, ...] = ()
    #: 单会话累计 token 上限（M5-6；``None`` = 不启用）。
    max_tokens: int | None = None
    #: 单会话累计成本上限（元，M5-6；``None`` = 不启用，需完整价目表才生效）。
    max_cost: float | None = None
    #: 估算价目表（每百万 token；缺省全空 = 只记 token 不算钱，M5-5/M5-6）。
    pricing: PriceTable = field(default_factory=PriceTable)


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
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError(f"timeout 必须是大于 0 的有限秒数，实际为 {timeout}")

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

    retry_max_attempts = int(
        _first(
            cli.get("retry_max_attempts"),
            environ.get("METEOR_RETRY_MAX_ATTEMPTS"),
            file_cfg.get("retry_max_attempts"),
            default=3,
        )
    )
    if retry_max_attempts < 1:
        raise ValueError(f"retry_max_attempts 必须大于 0，实际为 {retry_max_attempts}")

    retry_base_delay = float(
        _first(
            cli.get("retry_base_delay"),
            environ.get("METEOR_RETRY_BASE_DELAY"),
            file_cfg.get("retry_base_delay"),
            default=0.5,
        )
    )
    if not math.isfinite(retry_base_delay) or retry_base_delay < 0:
        raise ValueError(f"retry_base_delay 必须是非负的有限秒数，实际为 {retry_base_delay}")

    fallback_models = _parse_fallback_models(
        cli.get("fallback_models"),
        environ.get("METEOR_FALLBACK_MODELS"),
        file_cfg.get("fallback_models"),
    )

    raw_max_tokens = _first(
        cli.get("max_tokens"),
        environ.get("METEOR_MAX_TOKENS"),
        file_cfg.get("max_tokens"),
        default=None,
    )
    max_tokens: int | None
    if raw_max_tokens is None:
        max_tokens = None
    else:
        if isinstance(raw_max_tokens, bool):
            raise ValueError(f"max_tokens 必须是正整数，实际为 {raw_max_tokens!r}")
        try:
            max_tokens = int(raw_max_tokens)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"max_tokens 必须是正整数，实际为 {raw_max_tokens!r}") from exc
        if max_tokens <= 0:
            raise ValueError(f"max_tokens 必须大于 0，实际为 {max_tokens}")

    raw_max_cost = _first(
        cli.get("max_cost"),
        environ.get("METEOR_MAX_COST"),
        file_cfg.get("max_cost"),
        default=None,
    )
    max_cost: float | None
    if raw_max_cost is None:
        max_cost = None
    else:
        if isinstance(raw_max_cost, bool):
            raise ValueError(f"max_cost 必须是正数（元），实际为 {raw_max_cost!r}")
        try:
            max_cost = float(raw_max_cost)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"max_cost 必须是正数（元），实际为 {raw_max_cost!r}") from exc
        if not math.isfinite(max_cost) or max_cost <= 0:
            raise ValueError(f"max_cost 必须大于 0（元），实际为 {max_cost}")

    # 无价目表（或缺价项）时 ``cost_of`` 返回 None，``max_cost`` 自然不生效——
    # 不在这里报错：缺省不启用成本上限是文档约定（M5-5/M5-6）。
    pricing = _parse_pricing(_first(cli.get("pricing"), file_cfg.get("pricing"), default=None))

    return Config(
        api_key=api_key,
        base_url=base_url,
        model=model,
        workspace=workspace,
        max_steps=max_steps,
        timeout=timeout,
        harness_role=harness_role,
        max_output_chars=max_output_chars,
        retry_max_attempts=retry_max_attempts,
        retry_base_delay=retry_base_delay,
        fallback_models=fallback_models,
        max_tokens=max_tokens,
        max_cost=max_cost,
        pricing=pricing,
    )


def _parse_fallback_models(*candidates: Any) -> tuple[str, ...]:
    """按优先级取第一个非空的备用模型配置，解析并校验成 ``tuple[str, ...]``。

    CLI 给的是列表（``--fallback-model`` 可重复）；环境变量用逗号分隔；
    TOML 用字符串数组。空 / 未配置返回空元组（不降级）。
    """
    chosen: Any = None
    for candidate in candidates:
        if candidate is None or candidate == "" or candidate == ():
            continue
        chosen = candidate
        break
    if chosen is None:
        return ()

    if isinstance(chosen, str):
        raw_items: list[Any] = chosen.split(",")
    elif isinstance(chosen, (list, tuple)):
        raw_items = list(chosen)
    else:
        raise ValueError(f"fallback_models 必须是模型名数组，实际为 {chosen!r}")

    models: list[str] = []
    for item in raw_items:
        if not isinstance(item, str):
            raise ValueError(f"fallback_models 的每一项必须是字符串，实际为 {item!r}")
        name = item.strip()
        if not name:
            raise ValueError("fallback_models 不能包含空字符串")
        models.append(name)
    return tuple(models)


def _parse_pricing(raw: Any) -> PriceTable:
    """解析 ``config.toml`` 的 ``[pricing]`` 表（单位：**每百万 token**）。"""
    if raw is None:
        return PriceTable()
    if isinstance(raw, PriceTable):
        return raw
    if not isinstance(raw, Mapping):
        raise ValueError(
            "pricing 必须是表（config.toml 的 [pricing]，字段 input/cached/cache_creation/output，"
            + f"单位每百万 token），实际为 {type(raw).__name__}"
        )
    allowed = ("input", "cached", "cache_creation", "output")
    unknown = sorted(str(key) for key in raw if key not in allowed)
    if unknown:
        raise ValueError(
            f"pricing 含未知字段：{', '.join(unknown)}（可用：input、cached、cache_creation、output；"
            + "单位每百万 token）"
        )

    def pick(key: str) -> float | None:
        value = raw.get(key)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(
                f"pricing.{key} 必须是数字（单位：每百万 token），实际为 {value!r}"
            )
        numeric = float(value)
        if not math.isfinite(numeric) or numeric < 0:
            raise ValueError(
                f"pricing.{key} 必须是 >=0 的有限数字（单位：每百万 token），实际为 {value!r}"
            )
        return numeric

    return PriceTable(
        input_per_million=pick("input"),
        cached_per_million=pick("cached"),
        cache_creation_per_million=pick("cache_creation"),
        output_per_million=pick("output"),
    )
