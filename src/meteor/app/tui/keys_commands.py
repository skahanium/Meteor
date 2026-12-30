"""TUI ``/keys`` 命令的纯函数部分（解析、列表文案；不依赖 Textual，可单测）。

密钥捕获（不回显输入）在 ``app.py`` 里做——这里只负责参数解析与展示文本，
绝不包含密钥内容。
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass

from meteor.credentials import KeysStore, KeyProfile

__all__ = [
    "KEYS_USAGE",
    "KeysSetRequest",
    "keys_list_lines",
    "parse_keys_set",
]

KEYS_USAGE: tuple[str, ...] = (
    "用法：/keys list",
    "      /keys set <名字> [--base-url URL] [--model MODEL] [--storage auto|keyring|file] [--activate]",
    "      /keys use <名字>",
    "      /keys remove <名字> --yes",
    "（/keys set 会在输入框里不回显地读入 API Key；Esc 取消）",
)


def _profile_line(profile: KeyProfile, *, active: str) -> str:
    marker = "*" if profile.name == active else " "
    base_url = profile.base_url if profile.base_url is not None else "（继承）"
    model = profile.model if profile.model is not None else "（继承）"
    return (
        f"{marker} {profile.name:<16} storage={profile.storage:<7} "
        + f"fingerprint={profile.fingerprint or '--------'} "
        + f"base_url={base_url} model={model}"
    )


def keys_list_lines(store: KeysStore) -> list[str]:
    """列出全部配置档案（``*`` 标 active；只显示指纹，绝不显示密钥）。"""
    profiles = store.list_profiles()
    if not profiles:
        return ["（还没有配置档案）——用 /keys set <名字> 创建，或先用 meteor keys set <名字>。"]
    active = store.active
    lines = [f"配置档案（active = {active or '（无）'}）："]
    for profile in profiles:
        lines.append(_profile_line(profile, active=active))
    return lines


@dataclass(frozen=True)
class KeysSetRequest:
    """``/keys set`` 的参数（密钥在捕获阶段另读）。"""

    name: str
    base_url: str | None = None
    model: str | None = None
    storage: str = "auto"
    activate: bool = False


def parse_keys_set(argument: str) -> tuple[KeysSetRequest | None, list[str]]:
    """解析 ``/keys set <名字> [--base-url URL] [--model MODEL] [--storage ...] [--activate]``。

    成功返回 ``(请求, [])``；失败返回 ``(None, 要显示的错误 / 用法行)``。
    """
    try:
        tokens = shlex.split(argument)
    except ValueError as exc:
        return None, [f"参数解析失败：{exc}", *KEYS_USAGE]
    if not tokens:
        return None, list(KEYS_USAGE)
    name = tokens[0]
    base_url: str | None = None
    model: str | None = None
    storage = "auto"
    activate = False
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--activate":
            activate = True
            index += 1
            continue
        if token in ("--base-url", "--model", "--storage"):
            if index + 1 >= len(tokens):
                return None, [f"{token} 缺少值", *KEYS_USAGE]
            value = tokens[index + 1]
            if token == "--base-url":
                base_url = value
            elif token == "--model":
                model = value
            else:
                if value not in ("auto", "keyring", "file"):
                    return None, [
                        f"--storage 只能是 auto / keyring / file，实际为 {value!r}",
                        *KEYS_USAGE,
                    ]
                storage = value
            index += 2
            continue
        return None, [f"不认识的参数：{token}", *KEYS_USAGE]
    return KeysSetRequest(
        name=name, base_url=base_url, model=model, storage=storage, activate=activate
    ), []
