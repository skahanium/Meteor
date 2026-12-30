"""``meteor keys`` 子命令：列出 / 设置 / 切换 / 删除 API Key 配置档案（ADR-0027）。

在正常 argparse 之前路由（``meteor keys …``），不加载配置、不建会话、不触碰模型。
密钥只从交互式 ``getpass`` 或 ``--from-stdin`` 读入，**绝不进命令行参数**，输出里只显示
指纹与元信息。
"""

from __future__ import annotations

import argparse
import getpass
import sys
from collections.abc import Sequence
from typing import TextIO

from meteor.credentials import CredentialsError, KeysStore, KeyProfile

__all__ = ["run_keys_cli", "keys_list_lines"]


def keys_list_lines(store: KeysStore) -> list[str]:
    """列出全部配置档案的文本行（``*`` 标 active；绝不包含密钥）。"""
    profiles = store.list_profiles()
    if not profiles:
        return ["（还没有配置档案）——用 meteor keys set <名字> 创建。"]
    active = store.active
    lines = [f"配置档案（active = {active or '（无）'}）："]
    for profile in profiles:
        lines.append(_profile_line(profile, active=active))
    return lines


def _profile_line(profile: KeyProfile, *, active: str) -> str:
    marker = "*" if profile.name == active else " "
    base_url = profile.base_url if profile.base_url is not None else "（继承）"
    model = profile.model if profile.model is not None else "（继承）"
    return (
        f"{marker} {profile.name:<16} storage={profile.storage:<7} "
        + f"fingerprint={profile.fingerprint or '--------'} "
        + f"base_url={base_url} model={model}"
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="meteor keys",
        description="管理 API Key 配置档案（系统钥匙串为主、0600 文件回退）",
    )
    sub = parser.add_subparsers(dest="command", metavar="<子命令>")

    sub.add_parser("list", help="列出全部配置档案（只显示指纹，不显示密钥）")

    set_parser = sub.add_parser("set", help="新增或更新一个配置档案")
    set_parser.add_argument("name", help="配置档案名（字母、数字、点、下划线、连字符）")
    set_parser.add_argument("--base-url", dest="base_url", help="该档案使用的模型端点")
    set_parser.add_argument("--model", dest="model", help="该档案使用的默认模型")
    set_parser.add_argument(
        "--storage",
        choices=("auto", "keyring", "file"),
        default="auto",
        help="密钥存放位置：auto（钥匙串优先，失败回退 0600 文件）/ keyring / file",
    )
    set_parser.add_argument(
        "--activate", action="store_true", help="设置后立即把该档案设为 active"
    )
    set_parser.add_argument(
        "--from-stdin",
        action="store_true",
        dest="from_stdin",
        help="从标准输入读一行作为 API Key（脚本 / CI 用；交互终端请省略以不回显输入）",
    )

    use_parser = sub.add_parser("use", help="切换 active 配置档案")
    use_parser.add_argument("name", help="配置档案名")

    remove_parser = sub.add_parser("remove", help="删除一个配置档案（连同其密钥）")
    remove_parser.add_argument("name", help="配置档案名")
    remove_parser.add_argument("--yes", action="store_true", help="不询问确认直接删除")
    return parser


def _read_secret(*, from_stdin: bool, stdin: TextIO | None) -> str:
    stream = sys.stdin if stdin is None else stdin
    if from_stdin:
        line = stream.readline()
        if not line:
            raise CredentialsError("标准输入没有提供 API Key")
        return line.rstrip("\r\n")
    if stdin is None and stream.isatty():
        return getpass.getpass("API Key（不回显）：")
    raise CredentialsError(
        "当前不是交互终端，无法隐藏输入——请用 --from-stdin 从标准输入读入 API Key"
    )


def _confirm(question: str, *, stdin: TextIO | None, out: TextIO) -> bool | None:
    """交互确认：返回 ``True`` / ``False``；非交互输入返回 ``None``（调用方提示用 --yes）。"""
    stream = sys.stdin if stdin is None else stdin
    if stdin is None and not stream.isatty():
        return None
    out.write(question)
    out.flush()
    answer = stream.readline()
    return answer.strip().lower() in ("y", "yes")


def run_keys_cli(
    argv: Sequence[str],
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    store: KeysStore | None = None,
    stdin: TextIO | None = None,
) -> int:
    """执行 ``meteor keys <子命令>``；返回退出码（0 成功，2 失败）。"""
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv))
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.command is None:
        parser.print_help(out)
        return 0

    keys_store = store if store is not None else KeysStore()
    try:
        if args.command == "list":
            for line in keys_list_lines(keys_store):
                out.write(line + "\n")
            return 0

        if args.command == "set":
            secret = _read_secret(from_stdin=args.from_stdin, stdin=stdin)
            result = keys_store.set_profile(
                args.name,
                secret,
                base_url=args.base_url,
                model=args.model,
                storage=args.storage,
                activate=args.activate,
            )
            profile = result.profile
            out.write(
                f"已保存配置档案 {profile.name}（storage={profile.storage}，"
                + f"fingerprint={profile.fingerprint}）。\n"
            )
            if result.fallback_reason:
                out.write(
                    "注意：系统钥匙串不可用，已回退到 0600 文件（明文存储，不是加密）："
                    + f"{result.fallback_reason}\n"
                )
            for warning in result.warnings:
                out.write(f"注意：{warning}\n")
            if keys_store.active == profile.name:
                out.write(f"当前 active 配置档案：{profile.name}\n")
            return 0

        if args.command == "use":
            profile = keys_store.set_active(args.name)
            out.write(f"当前 active 配置档案：{profile.name}\n")
            return 0

        if args.command == "remove":
            if not args.yes:
                confirmed = _confirm(
                    f"删除配置档案 {args.name} 及其密钥？[y/N] ", stdin=stdin, out=out
                )
                if confirmed is None:
                    err.write("错误：当前不是交互终端——确认删除请加 --yes。\n")
                    return 2
                if not confirmed:
                    out.write("已取消。\n")
                    return 0
            result = keys_store.remove_profile(args.name)
            out.write(f"已删除配置档案 {result.name}。\n")
            for warning in result.warnings:
                out.write(f"注意：{warning}\n")
            return 0

        parser.print_help(err)
        return 2
    except CredentialsError as exc:
        err.write(f"错误：{exc}\n")
        return 2
