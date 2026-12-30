"""极简配置加载（标准库 tomllib + 环境变量 + CLI 覆盖）。

优先级从高到低：
1. CLI 参数覆盖（``overrides``）
2. 环境变量（``METEOR_API_KEY`` / ``DEEPSEEK_API_KEY``、``METEOR_BASE_URL``、
   ``METEOR_MODEL``、``METEOR_MAX_STEPS``、``METEOR_MAX_TOKENS``、``METEOR_MAX_COST``、
   ``METEOR_TIMEOUT``、``METEOR_HARNESS_ROLE``、
   ``METEOR_RETRY_MAX_ATTEMPTS``、``METEOR_RETRY_BASE_DELAY``、``METEOR_FALLBACK_MODELS``）
3. 配置档案（``meteor keys`` / TUI ``/keys`` 管理的命名档案；调用方解析后以
   ``profile`` 传入——本模块不做任何钥匙串或文件 I/O）
4. 配置文件（默认 ``~/.config/meteor/config.toml``，不存在时静默跳过）
5. 默认值（DeepSeek Chat Completions 端点 ``https://api.deepseek.com/v1``、``deepseek-chat``）

``api_key`` 的解析顺序：CLI > 环境变量 > 配置档案 > ``config.toml``；实际来源记在
``Config.api_key_source``（``cli`` / ``env`` / ``profile`` / ``config`` / 空串），
供启动时给出"明文 api_key 不推荐"之类的提示。``Config.api_key`` 的 ``repr`` 被关掉，
日志与异常打印配置对象不会带出密钥。

价目表在 ``config.toml`` 的 ``[pricing]`` 表（``input`` / ``cached`` /
``cache_creation`` / ``output``，**单位是每百万 token**）；缺省全空 = 不算成本。

钩子在 ``config.toml`` 的 ``[[hooks]]`` 表数组里声明（``name`` / ``point`` / ``kind`` /
``entry``，可选 ``timeout``）；技能目录在 ``[skills]`` 表的 ``dir``（缺省 ``<state_dir>/skills``）。**本模块只做结构校验**——入口的导入与"配置文件必须在工作区
之外"这类安全校验在 ``app/hooks_wiring.py``（装载期失败必须报错，不能静默跳过）。
"""

from __future__ import annotations

import math
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from meteor.credentials import ProfileSettings
from meteor.model.chat_completions import HarnessRoleMode
from meteor.types import HookKind, HookPoint, PriceTable

__all__ = [
    "DEFAULT_BASE_URL",
    "DEFAULT_MODEL",
    "DEFAULT_MAX_STEPS",
    "DEFAULT_TIMEOUT",
    "DEFAULT_CONFIG_PATH",
    "HOOK_POINTS",
    "HOOK_KINDS",
    "Config",
    "HookConfig",
    "McpServerConfig",
    "McpToolOverride",
    "apply_profile",
    "load_config",
]

DEFAULT_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_MODEL = "deepseek-chat"
DEFAULT_MAX_STEPS = 30
DEFAULT_TIMEOUT = 60.0
DEFAULT_CONFIG_PATH = Path.home() / ".config" / "meteor" / "config.toml"

#: 三个钩子点（与 ``types.HookPoint`` 一致；``loop.svg`` 画的就是这三个）。
HOOK_POINTS: tuple[HookPoint, ...] = ("before_request", "permission", "after_turn")
#: 两种钩子类型：观察型只记日志，闸门型只能加严（allow → deny）。
HOOK_KINDS: tuple[HookKind, ...] = ("observer", "gate")

#: 入口必须是 ``包.模块:属性`` 形式的 Python 可导入路径。
#: 任何带空格、斜杠或 shell 语法的写法都会被它拒掉——**不做子进程钩子**（ADR-0006 / D7）。
_ENTRY_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*$"
)
_HOOK_FIELDS = ("name", "point", "kind", "entry", "timeout")


@dataclass(frozen=True)
class McpToolOverride:
    """给某个 MCP 工具**显式**声明路径语义（默认 opaque；见 M6-12 的 Q13）。

    ``path_args`` 里的参数名必须存在于服务器给的 ``inputSchema`` 里（构造 ``Tool`` 时校验）。
    """

    name: str
    action: str = "read"
    path_args: tuple[str, ...] = ()


@dataclass(frozen=True)
class McpServerConfig:
    """``config.toml`` 里的一台 stdio MCP 服务器（``[[mcp]]``）。"""

    name: str
    command: tuple[str, ...]
    #: 额外环境变量（在白名单收窄之后叠加——是**你**给的，不是默认给它的）。
    env: tuple[tuple[str, str], ...] = ()
    #: 收窄：只注册这些工具（``None`` = 全部）。
    allowed_tools: tuple[str, ...] | None = None
    #: 单次请求（discover / list / call）的超时秒数；``None`` = 用客户端默认（拍的）。
    timeout: float | None = None
    #: 明确声明路径语义的工具（不写的工具保持 opaque 默认）。
    tools: tuple[McpToolOverride, ...] = ()


@dataclass(frozen=True)
class HookConfig:
    """``config.toml`` 里的一条 ``[[hooks]]`` 声明。

    只做结构校验（字段齐不齐、取值合不合法、名字重不重复）；**入口还没导入**——
    导入与"配置必须在工作区之外"的校验在 ``app/hooks_wiring.py``。
    """

    name: str
    point: HookPoint
    kind: HookKind
    entry: str
    #: 本钩子的超时秒数；``None`` = 用注册表默认（5 秒，**拍的**）。
    timeout: float | None = None



@dataclass(frozen=True)
class Config:
    """运行 Meteor 所需的最小配置集合（只放真正会变的维度）。"""

    #: API Key。``repr=False``：打印配置对象（日志、异常、调试）不会带出密钥。
    api_key: str = field(default="", repr=False)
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
    #: 钩子声明（M6-7；缺省空 = 不装任何钩子）。入口**尚未导入**，装载在 ``app/``。
    hooks: tuple[HookConfig, ...] = ()
    #: 技能目录（M6-8；``None`` = 用默认的 ``<state_dir>/skills``）。
    #: 目录**必须在工作区之外**——装载与每次 ``load_skill`` 都会校验（见 ``skills/loading.py``）。
    skills_dir: Path | None = None
    #: MCP 服务器声明（M6-12；缺省空 = 不启动任何 MCP 服务器）。只做 stdio。
    mcp: tuple[McpServerConfig, ...] = ()
    #: 本次实际读取的配置文件（默认路径或 ``--config`` 指定的）；装载钩子时要拿它
    #: 做"配置文件必须在工作区之外"的校验。
    source_path: Path | None = None
    #: 本次生效的配置档案名（``--profile`` / ``METEOR_PROFILE`` / active 档案）；空串 = 未用档案。
    profile: str = ""
    #: ``api_key`` 的实际来源：``cli`` / ``env`` / ``profile`` / ``config`` / 空串（没有 Key）。
    api_key_source: str = ""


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
    profile: ProfileSettings | None = None,
) -> Config:
    """按 CLI > 环境变量 > 配置档案 > TOML 配置文件 > 默认值 的顺序加载配置。

    ``profile`` 由调用方（CLI / TUI）解析后传入——本函数不做任何钥匙串或文件 I/O。
    """
    environ = os.environ if env is None else env
    source = config_path if config_path is not None else DEFAULT_CONFIG_PATH
    file_cfg = _load_toml(source, required=(config_path is not None))
    cli = dict(overrides) if overrides else {}

    def _first(*candidates: Any, default: Any) -> Any:
        for item in candidates:
            if item is not None and item != "":
                return item
        return default

    profile_key = profile.api_key if profile is not None else None
    profile_base_url = profile.base_url if profile is not None else None
    profile_model = profile.model if profile is not None else None

    api_key_candidates: list[tuple[str, Any]] = [
        ("cli", cli.get("api_key")),
        ("env", environ.get("METEOR_API_KEY")),
        ("env", environ.get("DEEPSEEK_API_KEY")),
        ("profile", profile_key),
        ("config", file_cfg.get("api_key")),
    ]
    api_key = ""
    api_key_source = ""
    for source_name, candidate in api_key_candidates:
        if candidate is not None and candidate != "":
            api_key = str(candidate)
            api_key_source = source_name
            break
    base_url = str(
        _first(
            cli.get("base_url"),
            environ.get("METEOR_BASE_URL"),
            profile_base_url,
            file_cfg.get("base_url"),
            default=DEFAULT_BASE_URL,
        )
    ).rstrip("/")
    model = str(
        _first(
            cli.get("model"),
            environ.get("METEOR_MODEL"),
            profile_model,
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

    # 钩子声明只做结构校验；入口导入与"配置必须在工作区之外"在 app/hooks_wiring.py。
    # 这里失败即报错（不跳过、不默认放行）——装载期失败必须大声。
    hooks = _parse_hooks(file_cfg.get("hooks"), source=source)
    mcp = _parse_mcp(file_cfg.get("mcp"), source=source)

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
        hooks=hooks,
        source_path=source,
        skills_dir=_parse_skills_dir(file_cfg.get("skills"), source=source),
        mcp=mcp,
        profile=profile.name if profile is not None else "",
        api_key_source=api_key_source,
    )


def apply_profile(config: Config, settings: ProfileSettings) -> Config:
    """把配置档案的显式字段叠加到配置上（TUI 热切换用；纯函数、无 I/O）。

    ``settings`` 给出的 ``base_url`` / ``model`` 覆盖 ``config`` 的对应值；没给
    （``None``）的保留 ``config`` 原值。``api_key`` 总是取档案的密钥，来源记为
    ``profile``；档案名记进 ``Config.profile``。其余字段原样保留。
    """
    return replace(
        config,
        api_key=settings.api_key,
        api_key_source="profile" if settings.api_key else "",
        base_url=(settings.base_url.rstrip("/") if settings.base_url is not None else config.base_url),
        model=settings.model if settings.model is not None else config.model,
        profile=settings.name,
    )


def _parse_skills_dir(raw: Any, *, source: Path) -> Path | None:
    """解析 ``config.toml`` 的 ``[skills]`` 表（目前只有 ``dir``）。

    只做结构校验；"必须在工作区之外"由装载处校验——**每次** ``load_skill`` 都要再校验一次，
    配置时校验过不代表运行时还成立（目录可能被换成符号链接）。
    """
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError(
            f"配置文件 {source} 的 skills 必须是表（config.toml 的 [skills]，字段 dir），"
            + f"实际为 {type(raw).__name__}"
        )
    unknown = sorted(str(key) for key in raw if key != "dir")
    if unknown:
        raise ValueError(
            f"配置文件 {source} 的 [skills] 含未知字段：{', '.join(unknown)}（可用：dir）"
        )
    value = raw.get("dir")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"配置文件 {source} 的 [skills] dir 必须是非空字符串，实际为 {value!r}")
    return Path(value.strip()).expanduser()


#: MCP 工具覆盖里允许声明的动作类型（不给 ``unknown``/``network``——那是判定的内部值）。
_MCP_ACTIONS = ("read", "write", "exec")
_MCP_FIELDS = ("name", "command", "env", "allowed_tools", "timeout", "tools")
_MCP_TOOL_FIELDS = ("name", "action", "path_args")


def _parse_mcp(raw: Any, *, source: Path) -> tuple[McpServerConfig, ...]:
    """解析 ``config.toml`` 的 ``[[mcp]]`` 表数组（**只做结构校验**）。

    每台服务器：``name`` / ``command``（数组），可选 ``env`` / ``allowed_tools`` /
    ``timeout`` / ``[[mcp.tools]]``（给某个工具显式声明路径语义）。
    """
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError(
            f"配置文件 {source} 的 mcp 必须写成表数组 [[mcp]]，实际为 {type(raw).__name__}"
        )
    parsed: list[McpServerConfig] = []
    seen: set[str] = set()
    for index, table in enumerate(raw, start=1):
        if not isinstance(table, dict):
            raise ValueError(f"配置文件 {source} 的第 {index} 台 MCP 服务器必须是表")
        name = table.get("name")
        label = f"mcp 第 {index} 台" + (f"（name={name!r}）" if isinstance(name, str) else "")
        unknown = sorted(str(key) for key in table if key not in _MCP_FIELDS)
        if unknown:
            raise ValueError(
                f"配置文件 {source} 的 {label} 含未知字段：{', '.join(unknown)}"
                + f"（可用：{', '.join(_MCP_FIELDS)}）"
            )
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"配置文件 {source} 的 {label} 缺少非空的 name")
        if "," in name or " " in name:
            # 名字进工具名（mcp__<server>__<tool>）——用逗号/空格会毁掉命名空间
            raise ValueError(f"配置文件 {source} 的 MCP 服务器名 {name!r} 不能含空格或逗号")
        if name in seen:
            raise ValueError(f"配置文件 {source} 的 MCP 服务器名 {name!r} 重复")
        seen.add(name)

        command = table.get("command")
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(part, str) and part for part in command)
        ):
            raise ValueError(
                f"配置文件 {source} 的 MCP 服务器 {name!r} 的 command 必须是非空字符串数组"
                + '（如 ["python", "-m", "my_mcp_server"]）'
            )

        raw_env = table.get("env")
        env: list[tuple[str, str]] = []
        if raw_env is not None:
            if not isinstance(raw_env, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in raw_env.items()
            ):
                raise ValueError(
                    f"配置文件 {source} 的 MCP 服务器 {name!r} 的 env 必须是字符串到字符串的表"
                )
            env = [(k, v) for k, v in raw_env.items()]

        raw_allowed = table.get("allowed_tools")
        allowed: tuple[str, ...] | None = None
        if raw_allowed is not None:
            if not isinstance(raw_allowed, list) or not all(
                isinstance(item, str) and item.strip() for item in raw_allowed
            ):
                raise ValueError(
                    f"配置文件 {source} 的 MCP 服务器 {name!r} 的 allowed_tools 必须是非空字符串数组"
                )
            allowed = tuple(item.strip() for item in raw_allowed)

        raw_timeout = table.get("timeout")
        timeout: float | None = None
        if raw_timeout is not None:
            if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
                raise ValueError(
                    f"配置文件 {source} 的 MCP 服务器 {name!r} 的 timeout 必须是正数（秒），"
                    + f"实际为 {raw_timeout!r}"
                )
            timeout = float(raw_timeout)
            if not math.isfinite(timeout) or timeout <= 0:
                raise ValueError(
                    f"配置文件 {source} 的 MCP 服务器 {name!r} 的 timeout 必须是大于 0 的有限秒数"
                )

        raw_tools = table.get("tools", [])
        if not isinstance(raw_tools, list):
            raise ValueError(
                f"配置文件 {source} 的 MCP 服务器 {name!r} 的 tools 必须写成表数组 [[mcp.tools]]"
            )
        overrides: list[McpToolOverride] = []
        seen_tools: set[str] = set()
        for position, entry in enumerate(raw_tools, start=1):
            if not isinstance(entry, dict):
                raise ValueError(
                    f"配置文件 {source} 的 MCP 服务器 {name!r} 的第 {position} 条 tools 必须是表"
                )
            bad = sorted(str(key) for key in entry if key not in _MCP_TOOL_FIELDS)
            if bad:
                raise ValueError(
                    f"配置文件 {source} 的 MCP 服务器 {name!r} 的第 {position} 条 tools 含未知字段："
                    + f"{', '.join(bad)}（可用：{', '.join(_MCP_TOOL_FIELDS)}）"
                )
            tool_name = entry.get("name")
            if not isinstance(tool_name, str) or not tool_name.strip():
                raise ValueError(
                    f"配置文件 {source} 的 MCP 服务器 {name!r} 的第 {position} 条 tools 缺少非空 name"
                )
            if tool_name in seen_tools:
                raise ValueError(
                    f"配置文件 {source} 的 MCP 服务器 {name!r} 里工具 {tool_name!r} 重复声明"
                )
            seen_tools.add(tool_name)
            action = entry.get("action", "read")
            if action not in _MCP_ACTIONS:
                raise ValueError(
                    f"配置文件 {source} 的 MCP 服务器 {name!r} 的工具 {tool_name!r} 的 "
                    + f"action={action!r} 非法（可用：{'、'.join(_MCP_ACTIONS)}）"
                )
            path_args = entry.get("path_args")
            if (
                not isinstance(path_args, list)
                or not path_args
                or not all(isinstance(a, str) and a.strip() for a in path_args)
            ):
                raise ValueError(
                    f"配置文件 {source} 的 MCP 服务器 {name!r} 的工具 {tool_name!r} 的 path_args "
                    + "必须是非空字符串数组"
                )
            overrides.append(
                McpToolOverride(
                    name=tool_name.strip(),
                    action=action,
                    path_args=tuple(a.strip() for a in path_args),
                )
            )

        parsed.append(
            McpServerConfig(
                name=name.strip(),
                command=tuple(command),
                env=tuple(env),
                allowed_tools=allowed,
                timeout=timeout,
                tools=tuple(overrides),
            )
        )
    return tuple(parsed)


def _parse_hooks(raw: Any, *, source: Path) -> tuple[HookConfig, ...]:
    """解析 ``config.toml`` 的 ``[[hooks]]`` 表数组（**只做结构校验**）。

    装载期的失败（入口不可导入、配置文件落在工作区内）由 ``app/hooks_wiring.py`` 负责；
    这里的失败同样是**启动即报错**——不跳过、不默认放行。
    """
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError(
            f"配置文件 {source} 的 hooks 必须写成表数组 [[hooks]]，"
            + f"实际为 {type(raw).__name__}"
        )

    parsed: list[HookConfig] = []
    seen: set[tuple[str, str]] = set()
    for index, table in enumerate(raw, start=1):
        if not isinstance(table, dict):
            raise ValueError(f"配置文件 {source} 的第 {index} 条 hooks 必须是表")
        name = table.get("name")
        label = f"hooks 第 {index} 条" + (f"（name={name!r}）" if isinstance(name, str) else "")

        unknown = sorted(str(key) for key in table if key not in _HOOK_FIELDS)
        if unknown:
            raise ValueError(
                f"配置文件 {source} 的 {label} 含未知字段：{', '.join(unknown)}"
                + f"（可用：{', '.join(_HOOK_FIELDS)}）"
            )
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"配置文件 {source} 的 {label} 缺少非空的 name")

        point = table.get("point")
        if point not in HOOK_POINTS:
            raise ValueError(
                f"配置文件 {source} 的钩子 {name!r} 的 point={point!r} 未知"
                + f"（可用：{'、'.join(HOOK_POINTS)}）"
            )
        kind = table.get("kind")
        if kind not in HOOK_KINDS:
            raise ValueError(
                f"配置文件 {source} 的钩子 {name!r} 的 kind={kind!r} 非法"
                + f"（可用：{'、'.join(HOOK_KINDS)}）"
            )
        if kind == "gate" and point == "after_turn":
            raise ValueError(
                f"配置文件 {source} 的钩子 {name!r} 是闸门型，却挂在 after_turn 上——"
                + "那个点上没有可拒绝的操作，闸门型注册进去只会“看起来在保护”。"
                + "请改成 observer，或把 point 换成 before_request / permission。"
            )

        entry = table.get("entry")
        if not isinstance(entry, str) or not _ENTRY_RE.match(entry):
            raise ValueError(
                f"配置文件 {source} 的钩子 {name!r} 的 entry={entry!r} 不是合法的 Python 入口——"
                + "必须是“包.模块:属性”形式（例：my_hooks.secret:deny_secrets）。"
                + "**不接受 shell 命令入口**：钩子一律在 harness 进程内跑（ADR-0006），"
                + "子进程钩子在钩子崩溃后 60/60 全部放行。"
            )

        raw_timeout = table.get("timeout")
        timeout: float | None
        if raw_timeout is None:
            timeout = None
        else:
            if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
                raise ValueError(
                    f"配置文件 {source} 的钩子 {name!r} 的 timeout 必须是正数（秒），"
                    + f"实际为 {raw_timeout!r}"
                )
            timeout = float(raw_timeout)
            if not math.isfinite(timeout) or timeout <= 0:
                raise ValueError(
                    f"配置文件 {source} 的钩子 {name!r} 的 timeout 必须是大于 0 的有限秒数，"
                    + f"实际为 {raw_timeout!r}"
                )

        key = (name.strip(), point)
        if key in seen:
            raise ValueError(
                f"配置文件 {source} 的钩子 {name!r} 在 {point!r} 上重复声明——"
                + "同一个点上名字必须唯一。"
            )
        seen.add(key)
        parsed.append(
            HookConfig(name=name.strip(), point=point, kind=kind, entry=entry, timeout=timeout)
        )
    return tuple(parsed)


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
