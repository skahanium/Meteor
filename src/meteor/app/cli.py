"""Meteor CLI 入口（``meteor`` 命令与 ``python -m meteor``）。"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from rich.console import Console
from rich.markup import escape as escape_markup

import meteor
from meteor.agent.handle import AgentHandle
from meteor.agent.recovery import RecoveryError
from meteor.agent.undo import describe_undo_outcome
from meteor.app.approver import TerminalApprover
from meteor.app.banner import (
    hook_banner_lines,
    mcp_banner_lines,
    permission_banner_lines,
    skill_banner_lines,
)
from meteor.app.hooks_wiring import (
    HookLoadError,
    describe_hooks,
    load_hooks,
    wire_hooks,
)
from meteor.app.json_mode import run_json_mode
from meteor.app.keys_cli import run_keys_cli
from meteor.app.mcp_wiring import close_mcp, wire_mcp
from meteor.mcp.tools import McpToolRegistrationError
from meteor.app.permissions import (
    PERMISSION_MODE_HELP,
    PERMISSION_MODES,
    wire_permissions,
)
from meteor.app.stream_render import StreamRenderer
from meteor.app.tui import NoTtyError, QueueApprover, require_tty, run_tui
from meteor.app.sandbox_wiring import wire_sandbox
from meteor.app.skills_wiring import resolve_skills_dir, wire_skills
from meteor.app.session_wiring import (
    wire_recovered_children,
    SessionStartup,
    SessionWiringError,
    describe_sessions,
    fork_session,
    resume_latest_session,
    resume_session,
    start_new_session,
    undo_session,
)
from meteor.app.tool_wiring import default_tool_registry
from meteor.app.turn import run_turn_with_sigint
from meteor.config import Config, load_config
from meteor.context.fork import ForkError, ForkPoint
from meteor.credentials import CredentialsError, KeysStore, ProfileSettings
from meteor.context.log import SessionLogError
from meteor.app.model_wiring import build_model_stack
from meteor.model.base import ModelError, ModelProvider
from meteor.model.chat_completions import is_loopback_url
from meteor.skills import SkillError
from meteor.session import (
    SessionBudget,
    SessionError,
    SessionInfo,
    SessionNotFoundError,
    list_sessions,
    load_session,
)
from meteor.types import AgentSpec, Boundary, Budget, PriceTable

__all__ = ["build_parser", "create_agent", "async_main", "main"]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="meteor",
        description="Meteor：一个从零实现的多智能体 harness",
    )
    parser.add_argument("-p", "--prompt", help="单次任务提示词（非交互模式）")
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_mode",
        help="以 JSONL 事件流输出（需配合 -p/--prompt）",
    )
    parser.add_argument("--model", help="模型名称（默认 deepseek-chat）")
    parser.add_argument("--base-url", help="模型端点 URL（默认 https://api.deepseek.com/v1）")
    parser.add_argument("--api-key", help="API Key（推荐通过环境变量 DEEPSEEK_API_KEY 设置）")
    parser.add_argument("--workspace", help="工作区目录（默认当前目录）")
    parser.add_argument(
        "--max-steps",
        type=int,
        help="单轮最大步数上限（默认 30）；恢复/分叉会话时显式传入会覆盖会话里的记录",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        dest="max_tokens",
        help=(
            "会话累计 token 上限（默认不启用）；显式传入的上限会记进会话，"
            "恢复/分叉时不带这个参数也沿用"
        ),
    )
    parser.add_argument(
        "--max-cost",
        type=float,
        dest="max_cost",
        help=(
            "会话累计成本上限（元，默认不启用；需在 config.toml 配 [pricing] 每百万 token）；"
            "显式传入的上限会记进会话，恢复/分叉时不带这个参数也沿用"
        ),
    )
    parser.add_argument("--timeout", type=float, help="单次模型请求超时秒数（默认 60）")
    parser.add_argument(
        "--retry-max-attempts",
        type=int,
        dest="retry_max_attempts",
        help="模型调用最大尝试次数（含第一次；1 表示关闭重试，默认 3）",
    )
    parser.add_argument(
        "--retry-base-delay",
        type=float,
        dest="retry_base_delay",
        help="重试指数退避的基础秒数（默认 0.5）",
    )
    parser.add_argument(
        "--fallback-model",
        action="append",
        dest="fallback_models",
        help="备用模型名（可重复；按给定顺序在主模型重试耗尽后降级）",
    )
    parser.add_argument(
        "--profile",
        help="本次使用的 API Key 配置档案名（不改 active；缺省用 active 档案，见 meteor keys）",
    )
    parser.add_argument("--config", type=Path, help="指定 TOML 配置文件路径")
    parser.add_argument(
        "--session",
        help="续写指定会话（会话 id，见 --list-sessions）",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="续写最近一个会话",
    )
    parser.add_argument(
        "--fork-at",
        type=int,
        dest="fork_at",
        metavar="N",
        help="从第 N 条用户消息之前分叉出新会话（原会话不动）",
    )
    parser.add_argument(
        "--list-sessions",
        action="store_true",
        dest="list_sessions",
        help="列出会话（按时间倒序）并退出",
    )
    parser.add_argument(
        "--list-hooks",
        action="store_true",
        dest="list_hooks",
        help="列出当前生效的钩子（挂在哪个点、观察型还是闸门型）并退出",
    )
    parser.add_argument(
        "--undo-last",
        type=int,
        dest="undo_last",
        metavar="N",
        help="撤销指定会话最近 N 条可逆写副作用（--session 指定会话，缺省取最近会话）",
    )
    parser.add_argument(
        "--undo-to",
        type=int,
        dest="undo_to",
        metavar="SEQ",
        help="撤销指定会话中 seq <= SEQ 的全部副作用（不可逆项跳过并如实报告）",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        dest="state_dir",
        help="会话状态目录（默认按 XDG / LOCALAPPDATA 规范）",
    )
    parser.add_argument(
        "--permission-mode",
        choices=PERMISSION_MODES,
        dest="permission_mode",
        help=PERMISSION_MODE_HELP,
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"meteor {meteor.__version__}",
    )
    return parser


def create_agent(config: Config, provider: ModelProvider) -> AgentHandle:
    """按配置组装根智能体句柄（单智能体 = 树里只有一个节点）。

    M1 的内存日志版本：测试与一次性任务仍可用它，不落盘。
    真实会话走 ``session_wiring``（从第一轮就落盘）。

    **不接 MCP**（M6-12）：MCP 服务器的启动是异步的（spawn + ``server/discover`` +
    ``tools/list``），而这是同步函数。要 MCP 请走真实会话（``_run_with_session`` 里
    ``await wire_mcp``），或在异步上下文里自己调 ``wire_mcp``。
    """
    agent = AgentHandle(
        id="root",
        spec=_spec_for(config),
        model=provider,
        tools=default_tool_registry(),
        max_output_chars=config.max_output_chars,
        prices=config.pricing,
    )
    # M6-2：沙箱状态要装——横幅报告的是实际生效的级别，不是探测结果。
    # M6-5：**必须先于** wire_permissions——判定器要按实际生效的级别决定
    # read-only 是否由操作系统强制（顺序反了只会退回保守的 ask）。
    wire_sandbox(agent)
    # M6-8：技能目录作为**只读根**交给判定器——边界内可读、写一律 deny。
    skills_dir = resolve_skills_dir(config)
    # M3-4：内存入口也要装判定器，否则单次任务与 TUI 行为不一致。
    wire_permissions(agent, workspace=config.workspace, readonly_roots=(skills_dir,))
    # M6-7：钩子装载失败必须报错（不跳过、不默认放行），所以这里直接向上抛。
    wire_hooks(agent, config)
    # M6-8：技能装载失败同样报错（缺"怎么验证做对了"一节等）。
    wire_skills(agent, skills_dir=skills_dir)
    # M5-3/M5-4：若传进来的是可重绑定的模型栈，把尝试/降级事件记到这个句柄。
    bind = getattr(provider, "bind_agent", None)
    if callable(bind):
        bind(agent)
    return agent


def _spec_for(config: Config) -> AgentSpec:
    return AgentSpec(
        name="root",
        model=config.model,
        boundary=Boundary(workspace=config.workspace),
        budget=Budget(
            max_steps=config.max_steps,
            max_tokens=config.max_tokens,
            max_cost=config.max_cost,
        ),
    )


def _session_meta_line(startup: SessionStartup) -> dict[str, object]:
    """恢复/分叉时给 JSON 模式的 ``session_restored`` 事件（让脚本知道自己在哪条分支上）。"""
    payload: dict[str, object] = {
        # 与其他事件一样自描述并带血缘字段（ADR-0011 要求 1、2），
        # 消费者才能用同一套逻辑处理全部输出行。
        "type": "session_restored",
        "agent_id": startup.agent.id,
        "parent_id": startup.agent.parent_id,
        "kind": startup.kind,
        "session_id": startup.info.session_id,
        "restored_events": startup.restored_events,
        "model": startup.agent.spec.model,
        "workspace": str(startup.agent.spec.boundary.workspace),
        # 本次生效的预算（含沿用会话记录的部分），让脚本知道上限从哪来。
        "budget": {
            "max_steps": startup.agent.spec.budget.max_steps,
            "max_tokens": startup.agent.spec.budget.max_tokens,
            "max_cost": startup.agent.spec.budget.max_cost,
        },
    }
    if startup.budget_note:
        payload["budget_note"] = startup.budget_note
    if startup.fork_point is not None:
        payload["fork_point"] = startup.fork_point
    if startup.base_session_id is not None:
        payload["base_session_id"] = startup.base_session_id
    if startup.warnings:
        payload["warnings"] = list(startup.warnings)
    if startup.problems:
        payload["problems"] = list(startup.problems)
    return payload


def _startup_for(
    args: argparse.Namespace, config: Config, provider: ModelProvider
) -> SessionStartup:
    """按 CLI 参数决定新建 / 恢复 / 分叉。

    三种来源互斥：``--fork-at`` 优先于 ``--session``，``--session`` 优先于 ``--resume``。
    恢复与分叉默认保留 ``session.json`` 记录的 ``model`` / ``workspace``，
    只有用户在命令行显式传入 ``--model`` / ``--workspace`` 时才覆盖。
    预算上限是同一条规则：命令行显式传入的 ``--max-*`` > 会话里记录的上限 >
    环境变量 / ``config.toml`` / 默认值。所以恢复与分叉只把**命令行给过的**上限
    当作显式指定（``args.max_*``，没给就是 ``None``），其余交给接线层按会话记录补齐；
    新建会话则用解析后的全部配置生效，但只把命令行给过的上限记进会话。
    """
    tools = default_tool_registry()
    state_dir = args.state_dir
    model_override = args.model
    workspace_override = config.workspace if args.workspace is not None else None

    if args.fork_at is not None:
        base = _resolve_base_session(args, config, state_dir)
        return fork_session(
            base,
            ForkPoint.before_user_message(args.fork_at),
            provider=provider,
            tools=tools,
            state_dir=state_dir,
            model_override=model_override,
            workspace_override=workspace_override,
            max_steps=args.max_steps,
            max_tokens=args.max_tokens,
            max_cost=args.max_cost,
            fallback_budget=_spec_for(config).budget,
            pricing=config.pricing,
            max_output_chars=config.max_output_chars,
        )
    if args.session:
        return resume_session(
            args.session,
            provider=provider,
            tools=tools,
            state_dir=state_dir,
            model_override=model_override,
            workspace_override=workspace_override,
            max_steps=args.max_steps,
            max_tokens=args.max_tokens,
            max_cost=args.max_cost,
            fallback_budget=_spec_for(config).budget,
            pricing=config.pricing,
            max_output_chars=config.max_output_chars,
        )
    if args.resume:
        return resume_latest_session(
            provider=provider,
            tools=tools,
            state_dir=state_dir,
            workspace=config.workspace,
            model_override=model_override,
            workspace_override=workspace_override,
            max_steps=args.max_steps,
            max_tokens=args.max_tokens,
            max_cost=args.max_cost,
            fallback_budget=_spec_for(config).budget,
            pricing=config.pricing,
            max_output_chars=config.max_output_chars,
        )
    return start_new_session(
        model=config.model,
        workspace=config.workspace,
        provider=provider,
        tools=tools,
        spec=_spec_for(config),
        state_dir=state_dir,
        max_output_chars=config.max_output_chars,
        pricing=config.pricing,
        budget_pins=SessionBudget(
            max_steps=args.max_steps,
            max_tokens=args.max_tokens,
            max_cost=args.max_cost,
        ),
    )


def _cost_limit_warning(budget: Budget, pricing: PriceTable) -> str:
    """成本上限靠价目表算钱；没有价目表它永远不会触发——必须说出来，不能让用户
    以为"上限已经设了"。返回要展示的那句话；不需要提示时返回空串。

    看的是**生效的**预算：恢复 / 分叉会话时上限可能沿用会话里的记录，
    而不是本次启动的参数。
    """
    if budget.max_cost is None or pricing.is_complete:
        return ""
    return (
        f"注意：成本上限（max_cost={budget.max_cost:g}）已设置，"
        + "但 [pricing] 价目表缺失或不完整，成本上限不会生效"
        + "（步数与 token 上限不受影响）。"
    )


def _run_undo_mode(
    args: argparse.Namespace,
    config: Config,
    out_stream: TextIO,
    err_stream: TextIO,
) -> int:
    """执行 ``--undo-last`` / ``--undo-to``（本地 harness 行为，不需要模型/API Key）。"""
    if args.undo_last is not None and args.undo_to is not None:
        err_stream.write("错误：--undo-last 与 --undo-to 只能二选一。\n")
        return 2
    if args.undo_last is not None and args.undo_last < 1:
        err_stream.write("错误：--undo-last 必须是大于 0 的整数。\n")
        return 2
    if args.undo_to is not None and args.undo_to < 0:
        err_stream.write("错误：--undo-to 必须是非负整数。\n")
        return 2
    if args.fork_at is not None:
        err_stream.write("错误：撤销模式不能与 --fork-at 同时使用。\n")
        return 2
    if args.resume:
        err_stream.write(
            "错误：撤销模式不能与 --resume 同时使用（用 --session <id> 指定，缺省取最近会话）。\n"
        )
        return 2
    if args.prompt is not None:
        err_stream.write("错误：撤销模式不执行任务，不能与 -p/--prompt 同时使用。\n")
        return 2

    state_dir = args.state_dir
    try:
        if args.session:
            info = load_session(args.session, state_dir=state_dir)
        else:
            sessions = list_sessions(state_dir=state_dir, workspace=config.workspace)
            if not sessions:
                raise SessionWiringError(
                    "没有可撤销的会话"
                    + (f"（工作区 {config.workspace}）" if args.workspace else "")
                    + "。请先用 --session <id> 指定，或先跑一次会话。"
                )
            info = sessions[0]
        outcome = undo_session(
            info,
            until_seq=args.undo_to,
            last_n=args.undo_last,
            reason=(
                f"CLI --undo-last {args.undo_last}"
                if args.undo_last is not None
                else f"CLI --undo-to {args.undo_to}"
            ),
        )
    except (SessionWiringError, SessionError, SessionLogError) as exc:
        err_stream.write(f"撤销错误：{exc}\n")
        return 2

    if args.json_mode:
        assert outcome.event is not None
        out_stream.write(
            json.dumps(outcome.event.to_dict(), ensure_ascii=False) + "\n"
        )
        out_stream.flush()
    else:
        out_stream.write(describe_undo_outcome(outcome) + "\n")
    return 0


def _resolve_base_session(
    args: argparse.Namespace, config: Config, state_dir: Path | None
) -> SessionInfo:
    """分叉的源会话：``--session <id>`` 指定，否则取最近一个。"""
    if args.session:
        try:
            return load_session(args.session, state_dir=state_dir)
        except SessionNotFoundError as exc:
            raise SessionWiringError(str(exc)) from exc
    sessions = list_sessions(state_dir=state_dir, workspace=config.workspace)
    if not sessions:
        raise SessionWiringError(
            "没有可分叉的会话：先用不带 --fork-at 的方式跑一次，或用 --session <id> 指定。"
        )
    return sessions[0]


async def async_main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    out_stream = sys.stdout if stdout is None else stdout
    err_stream = sys.stderr if stderr is None else stderr
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    if raw_argv and raw_argv[0] == "keys":
        # ``meteor keys …`` 在正常参数解析之前路由：不加载配置、不建会话、不碰模型。
        return run_keys_cli(raw_argv[1:], stdout=out_stream, stderr=err_stream)

    parser = build_parser()
    args = parser.parse_args(raw_argv)

    overrides = {
        "model": args.model,
        "base_url": args.base_url,
        "api_key": args.api_key,
        "workspace": args.workspace,
        "max_steps": args.max_steps,
        "max_tokens": args.max_tokens,
        "max_cost": args.max_cost,
        "timeout": args.timeout,
        "retry_max_attempts": args.retry_max_attempts,
        "retry_base_delay": args.retry_base_delay,
        "fallback_models": args.fallback_models,
    }
    try:
        base_config = load_config(overrides=overrides, config_path=args.config)
    except (FileNotFoundError, ValueError) as exc:
        err_stream.write(f"配置错误：{exc}\n")
        return 2

    # 早退路径（列会话 / 列钩子 / 离线撤销）不解析密钥、不碰钥匙串与 keys.toml。
    if args.list_sessions:
        out_stream.write(
            describe_sessions(state_dir=args.state_dir, workspace=base_config.workspace)
        )
        return 0

    if args.list_hooks:
        # 装载期失败不静默：点名是哪个钩子、为什么装不上，退出码 2。
        try:
            registry = load_hooks(base_config)
        except HookLoadError as exc:
            err_stream.write(f"钩子装载错误：{exc}\n")
            return 2
        out_stream.write(describe_hooks(registry))
        return 0

    if args.undo_last is not None or args.undo_to is not None:
        return _run_undo_mode(args, base_config, out_stream, err_stream)

    keys_store = KeysStore()
    profile_settings: ProfileSettings | None = None
    explicit_key = bool(
        args.api_key
        or os.environ.get("METEOR_API_KEY")
        or os.environ.get("DEEPSEEK_API_KEY")
    )
    requested_profile = args.profile or os.environ.get("METEOR_PROFILE", "").strip()
    try:
        if requested_profile:
            meta = keys_store.get_profile(requested_profile)
            secret = "" if explicit_key else keys_store.get_secret(requested_profile)
            profile_settings = ProfileSettings(
                name=meta.name,
                api_key=secret,
                base_url=meta.base_url,
                model=meta.model,
            )
        elif not explicit_key:
            active = keys_store.active
            if active:
                meta = keys_store.get_profile(active)
                profile_settings = ProfileSettings(
                    name=meta.name,
                    api_key=keys_store.get_secret(active),
                    base_url=meta.base_url,
                    model=meta.model,
                )
    except CredentialsError as exc:
        err_stream.write(f"配置错误：{exc}\n")
        return 2
    key_warnings: list[str] = []

    config = (
        load_config(overrides=overrides, config_path=args.config, profile=profile_settings)
        if profile_settings is not None
        else base_config
    )

    if not config.workspace.is_dir():
        err_stream.write(f"配置错误：工作区目录不存在或不是目录：{config.workspace}\n")
        return 2

    if not config.api_key and not is_loopback_url(config.base_url):
        err_stream.write(
            "缺少 API Key：请设置环境变量 DEEPSEEK_API_KEY（或 METEOR_API_KEY），"
            + "或用 meteor keys set <名字> 保存到系统钥匙串（meteor keys use <名字> 切换），"
            + "或在 ~/.config/meteor/config.toml 中配置 api_key。\n"
        )
        return 2

    if config.api_key_source == "config":
        key_warnings.append(
            "config.toml 里的明文 api_key 已不推荐——"
            + "请用 meteor keys set <名字> 迁移到系统钥匙串，并删除 config.toml 里那一行"
        )
    elif config.api_key_source == "cli":
        key_warnings.append(
            "--api-key 会出现在进程列表（ps）里——"
            + "请改用 meteor keys set <名字> 或环境变量 DEEPSEEK_API_KEY"
        )

    prompt = args.prompt
    if args.json_mode and not prompt:
        err_stream.write("错误：--json 模式需要通过 -p/--prompt 提供任务内容。\n")
        return 2

    if args.session and args.resume:
        err_stream.write("错误：--session 与 --resume 只能二选一。\n")
        return 2

    if prompt is None and not args.json_mode:
        # 无 TTY 时 TUI 根本起不来：必须在**建会话之前**就报错，否则会先在磁盘上
        # 留下一个空会话（它还会成为 /sessions 里"最新"的一个与 --resume 的默认目标）。
        try:
            require_tty()
        except NoTtyError as exc:
            err_stream.write(f"错误：{exc}\n")
            return 2

    stack = build_model_stack(config)
    try:
        # 每次运行都落盘：M2 的验收场景是"建会话 → 中断 → 恢复"，
        # 不落盘的话 --resume / --fork-at 永远没有可用的源会话。
        try:
            startup = _startup_for(args, config, stack)
        except (
            SessionWiringError,
            SessionError,
            RecoveryError,
            ForkError,
            SessionLogError,
        ) as exc:
            err_stream.write(f"会话错误：{exc}\n")
            return 2

        # 成本上限不生效的提示：TUI 接管终端后 stderr 会被备用屏幕盖住，改为通知区里的一行。
        cost_warning = _cost_limit_warning(startup.agent.spec.budget, config.pricing)
        if cost_warning and not (prompt is None and not args.json_mode):
            err_stream.write(cost_warning + "\n")
        try:
            return await _run_with_session(
                startup,
                args,
                prompt,
                out_stream,
                config,
                err_stream,
                cost_warning=cost_warning,
                base_config=base_config,
                keys=keys_store,
                warnings=key_warnings,
            )
        except HookLoadError as exc:
            # 装载期失败不静默：点名是哪个钩子、为什么装不上，退出码 2。
            err_stream.write(f"钩子装载错误：{exc}\n")
            return 2
        except SkillError as exc:
            # 技能装载失败同样不静默：点名是哪个文件、缺哪一节，退出码 2。
            err_stream.write(f"技能装载错误：{exc}\n")
            return 2
        except McpToolRegistrationError as exc:
            # MCP 工具注册失败（schema 不支持 / path_args 写错 / 重名）同样不静默。
            err_stream.write(f"MCP 工具注册错误：{exc}\n")
            return 2
        finally:
            # M6-12：会话收尾时关掉 MCP 服务器（关 stdin → 宽限 → 清进程组）。
            await close_mcp(startup.agent)
            startup.close()
    finally:
        await stack.aclose()


async def _run_with_session(
    startup: SessionStartup,
    args: argparse.Namespace,
    prompt: str | None,
    out_stream: TextIO,
    config: Config,
    err_stream: TextIO,
    cost_warning: str = "",
    *,
    base_config: Config | None = None,
    keys: KeysStore | None = None,
    warnings: Sequence[str] = (),
) -> int:
    """会话路径：先声明自己在哪条分支上，再跑任务。

    Args:
        out_stream: 任务输出（JSON 模式下**只**能写 JSONL——诊断信息一律走 ``err_stream``，
            否则一行 rich 文本就会把事件流写坏）。
        err_stream: 诊断输出（权限 / MCP 的警告与错误）。
    """
    agent = startup.agent

    # M3-4 装配：判定器总是装；审批器按前端选——JSON 模式永不弹窗，
    # 单次任务模式（-p）用终端审批（可被 Ctrl-C 取消）。
    console_for_permissions = Console(file=out_stream)
    #: 诊断信息写哪里：JSON 模式下必须是 stderr（stdout 是 JSONL，混进一行就坏了）。
    diagnostics = Console(file=err_stream) if args.json_mode else console_for_permissions
    # M7-12：不带 -p 的交互模式进 TUI（REPL 已退役）；TUI 用队列式审批器——
    # 等回答时界面不卡住，人用 F1 / F2 回答队头。-p 单次模式仍用终端审批器。
    use_tui = prompt is None and not args.json_mode
    notices: list[str] = []
    approver: object | None = None
    if use_tui:
        approver = QueueApprover()
    elif not args.json_mode:
        approver = TerminalApprover(console=console_for_permissions, cancel=agent.cancel)
    # M6-2：新建 / 恢复 / 分叉三条路径都要装沙箱状态——降级时记一条事件，
    # 横幅报告实际生效的级别。M6-5：**必须先于** wire_permissions（见 create_agent）。
    wire_sandbox(agent)
    # M6-8：技能目录（配置优先，否则 <state_dir>/skills）作为只读根交给判定器。
    skills_dir = resolve_skills_dir(config, state_dir=args.state_dir)
    permission_warnings, permission_errors = wire_permissions(
        agent,
        mode=args.permission_mode,
        approver=approver,
        session=startup.info,
        readonly_roots=(skills_dir,),
    )
    # 恢复 / 分叉接回来的子节点不能带着"没有判定器"的状态留在树上（fail-open）。
    wire_recovered_children(agent)
    # M6-7：钩子按配置装载（新建 / 恢复 / 分叉三条路径都走这里，所以配置不会随会话漂移）。
    # 装载失败抛 HookLoadError，由 async_main 报出来并以退出码 2 结束——不跳过、不默认放行。
    wire_hooks(agent, config)
    # M6-8：技能装载失败抛 SkillError，同样由 async_main 报错退出（不静默接受）。
    skills = wire_skills(agent, skills_dir=skills_dir)
    # M6-12：按 [[mcp]] 启动 MCP 服务器并一次性注册工具。连接失败不致命——记事件、
    # 横幅说清、会话照常；服务器子进程与 bash 同款（child_env 收窄 + 沙箱包装）。
    mcp_runtime = await wire_mcp(agent, config)
    if use_tui:
        # TUI 接管整个终端：诊断信息不能打印到 stdout（会被备用屏幕盖住），改为通知区里的行。
        if cost_warning:
            notices.append(cost_warning)
        notices.extend(f"注意：{warning}" for warning in warnings)
        notices.extend(f"注意：{warning}" for warning in mcp_runtime.warnings)
        notices.extend(f"注意：{warning}" for warning in permission_warnings)
        notices.extend(f"权限配置错误：{error}" for error in permission_errors)
        notices.extend(permission_banner_lines(agent.spec.boundary, agent.sandbox))
        notices.extend(hook_banner_lines(agent.hooks))
        notices.extend(skill_banner_lines(skills, skills_dir))
        notices.extend(mcp_banner_lines(agent.mcp))
    else:
        for warning in warnings:
            diagnostics.print(f"[yellow]注意：{escape_markup(warning)}[/yellow]", highlight=False)
        for warning in mcp_runtime.warnings:
            diagnostics.print(f"[yellow]注意：{escape_markup(warning)}[/yellow]", highlight=False)
        for warning in permission_warnings:
            diagnostics.print(f"[yellow]注意：{escape_markup(warning)}[/yellow]", highlight=False)
        for error in permission_errors:
            diagnostics.print(f"[bold red]权限配置错误：{escape_markup(error)}[/bold red]",
                              highlight=False)
        if not args.json_mode:
            for line in permission_banner_lines(agent.spec.boundary, agent.sandbox):
                console_for_permissions.print(line, highlight=False)
            for line in hook_banner_lines(agent.hooks):
                console_for_permissions.print(line, highlight=False)
            for line in skill_banner_lines(skills, skills_dir):
                console_for_permissions.print(line, highlight=False)
            for line in mcp_banner_lines(agent.mcp):
                console_for_permissions.print(line, highlight=False)

    if args.json_mode:
        assert prompt is not None
        # 只在恢复/分叉时先发 session_restored（施工单要求），让脚本知道自己在哪条分支上。
        # 新建会话不发：M1 的 JSON 模式行为零回归，首条事件仍然是 user_message。
        if startup.kind != "new":
            out_stream.write(
                json.dumps(_session_meta_line(startup), ensure_ascii=False) + "\n"
            )
            out_stream.flush()
        exit_code, _ = await run_json_mode(agent, prompt, stream=out_stream)
        return exit_code

    console = Console(file=out_stream)
    session_line = (
        f"会话 {startup.info.session_id}"
        + (f"（{startup.kind}，{startup.restored_events} 条事件）" if startup.kind != "new" else "")
    )
    if use_tui:
        notices.append(session_line)
        notices.extend(f"注意：{warning}" for warning in startup.warnings)
        if startup.budget_note:
            notices.append(startup.budget_note)
        notices.append(
            "命令：/help 帮助，/keys 密钥档案，/snapshot 快照，/sessions 会话，"
            + "/fork <N> 分叉，/undo [N] 撤销，/exit 退出。"
        )
        try:
            return await run_tui(
                agent,
                approver=approver if isinstance(approver, QueueApprover) else None,
                session_info=startup.info,
                state_dir=args.state_dir,
                notices=tuple(notices),
                config=config,
                base_config=base_config if base_config is not None else config,
                keys=keys,
            )
        except NoTtyError as exc:
            console.print(f"[bold red]错误：{exc}[/bold red]", highlight=False)
            return 2
    console.print(f"[dim]{session_line}[/dim]", highlight=False)
    for warning in startup.warnings:
        console.print(f"[yellow]注意：{escape_markup(warning)}[/yellow]", highlight=False)
    if startup.budget_note:
        console.print(f"[dim]{escape_markup(startup.budget_note)}[/dim]", highlight=False)
    if prompt is not None:
        renderer = StreamRenderer(console)
        unsubscribe = agent.events.add_listener(renderer)
        try:
            agent.add_user_message(prompt)
            try:
                result = await run_turn_with_sigint(agent)
            except ModelError:
                return 1
            return 130 if result.cancelled else 0
        finally:
            unsubscribe()

    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """命令行同步入口（对应 pyproject.toml 的 ``meteor`` 脚本）。"""
    try:
        code = asyncio.run(async_main(argv))
    except KeyboardInterrupt:
        code = 130
    if argv is None:
        raise SystemExit(code)
    return code
