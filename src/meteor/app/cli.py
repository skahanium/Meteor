"""Meteor CLI 入口（``meteor`` 命令与 ``python -m meteor``）。"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from rich.console import Console

import meteor
from meteor.agent.handle import AgentHandle
from meteor.app.json_mode import run_json_mode
from meteor.app.repl import ReplRenderer, run_repl
from meteor.app.turn import run_turn_with_sigint
from meteor.config import Config, load_config
from meteor.model.base import ModelError
from meteor.model.chat_completions import ChatCompletionsProvider, is_loopback_url
from meteor.tools import create_builtin_registry
from meteor.types import AgentSpec, Boundary, Budget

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
    parser.add_argument("--max-steps", type=int, help="单轮最大步数上限（默认 30）")
    parser.add_argument("--timeout", type=float, help="单次模型请求超时秒数（默认 60）")
    parser.add_argument("--config", type=Path, help="指定 TOML 配置文件路径")
    parser.add_argument(
        "--version",
        action="version",
        version=f"meteor {meteor.__version__}",
    )
    return parser


def create_agent(config: Config, provider: ChatCompletionsProvider) -> AgentHandle:
    """按配置组装根智能体句柄（单智能体 = 树里只有一个节点）。"""
    spec = AgentSpec(
        name="root",
        model=config.model,
        boundary=Boundary(workspace=config.workspace),
        budget=Budget(max_steps=config.max_steps),
    )
    return AgentHandle(
        id="root",
        spec=spec,
        model=provider,
        tools=create_builtin_registry(),
        max_output_chars=config.max_output_chars,
    )


async def async_main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    out_stream = sys.stdout if stdout is None else stdout
    err_stream = sys.stderr if stderr is None else stderr

    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    overrides = {
        "model": args.model,
        "base_url": args.base_url,
        "api_key": args.api_key,
        "workspace": args.workspace,
        "max_steps": args.max_steps,
        "timeout": args.timeout,
    }
    try:
        config = load_config(overrides=overrides, config_path=args.config)
    except (FileNotFoundError, ValueError) as exc:
        err_stream.write(f"配置错误：{exc}\n")
        return 2

    if not config.workspace.is_dir():
        err_stream.write(f"配置错误：工作区目录不存在或不是目录：{config.workspace}\n")
        return 2

    if not config.api_key and not is_loopback_url(config.base_url):
        err_stream.write(
            "缺少 API Key：请设置环境变量 DEEPSEEK_API_KEY（或 METEOR_API_KEY），"
            + "或在 ~/.config/meteor/config.toml 中配置 api_key。\n"
        )
        return 2

    prompt = args.prompt
    if args.json_mode and not prompt:
        err_stream.write("错误：--json 模式需要通过 -p/--prompt 提供任务内容。\n")
        return 2

    async with ChatCompletionsProvider(
        base_url=config.base_url,
        api_key=config.api_key,
        default_model=config.model,
        timeout=config.timeout,
        harness_role=config.harness_role,
    ) as provider:
        agent = create_agent(config, provider)

        if args.json_mode:
            assert prompt is not None
            exit_code, _ = await run_json_mode(agent, prompt, stream=out_stream)
            return exit_code

        console = Console(file=out_stream)
        if prompt is not None:
            renderer = ReplRenderer(console)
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

        return await run_repl(agent, console=console)


def main(argv: Sequence[str] | None = None) -> int:
    """命令行同步入口（对应 pyproject.toml 的 ``meteor`` 脚本）。"""
    try:
        code = asyncio.run(async_main(argv))
    except KeyboardInterrupt:
        code = 130
    if argv is None:
        raise SystemExit(code)
    return code
