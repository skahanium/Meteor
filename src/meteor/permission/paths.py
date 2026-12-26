"""路径规范化与边界包含判定（ADR-0018）。

**判定的一切都建立在规范化之上**：比较两个路径是否"在同一个目录里"之前，
必须先 ``resolve()``——否则 ``workspace/../~/.ssh`` 与符号链接
``workspace/link -> ~/.ssh`` 看起来都在工作区里，实际指向别处。

三条纪律：

* **先解析再比较**（防符号链接逃逸）：``resolve()`` 跟随符号链接，
  ``workspace/link/id_rsa`` 会解析成 ``~/.ssh/id_rsa``，于是判定为越界；
* **大小写按文件系统语义**（轻层跨平台，ADR-0007）：Linux 敏感；Windows 不敏感
  （``os.path.normcase``）；**macOS 也不敏感**（APFS / HFS+ 默认如此），而
  ``normcase`` 在 POSIX 上什么都不做——``SESSIONS/x`` 与 ``sessions/x`` 是同一个文件，
  却会被当成两个路径。宪法层靠"路径是否落在会话目录里"来拦模型，一次大小写变形就能
  绕过，所以 macOS 上比较前统一 ``casefold``；
* **路径不存在也能判定**：``resolve(strict=False)`` 不要求路径存在，
  写一个新文件时它还没落盘，判定照样要给出结论。

本模块只依赖标准库——它被 ``permission/`` 的其余部分使用，不认识规则、模式或工具。
"""

from __future__ import annotations

import os
import sys
import unicodedata
from pathlib import Path

__all__ = ["normalize", "is_within", "is_within_any", "display_path"]


def normalize(path: Path | str) -> Path:
    """把路径解析成**绝对、无符号链接、无 ``..``** 的形式。

    不要求路径存在（写文件时目标还没落盘）。
    """
    return Path(path).expanduser().resolve()


#: macOS 的 APFS / HFS+ 默认大小写不敏感，而 ``os.path.normcase`` 在所有 POSIX 上都是
#: 恒等函数。Linux 上挂载的大小写不敏感文件系统（如容器绑定挂载的 macOS 目录）不在
#: 识别范围内——那种环境下应把状态目录放在大小写敏感的文件系统上。
_CASE_INSENSITIVE = sys.platform in {"darwin", "win32"}


def _normcase(path: Path) -> str:
    """按文件系统语义归一：Linux 区分大小写；Windows / macOS 不区分。

    同时做 Unicode NFC 归一化：macOS 按归一化后的形式比较文件名，
    "é"（一个码位）与 "e + 组合重音" 是同一个名字。
    """
    text = unicodedata.normalize("NFC", os.path.normcase(str(path)))
    return text.casefold() if _CASE_INSENSITIVE else text


def is_within(path: Path | str, root: Path | str) -> bool:
    """判断 ``path`` 是否落在 ``root`` 之内（``root`` 本身也算）。

    两边都先规范化——调用方不必自己保证已经 ``resolve()`` 过。
    """
    resolved = normalize(path)
    root_resolved = normalize(root)
    if _normcase(resolved) == _normcase(root_resolved):
        return True
    return any(_normcase(parent) == _normcase(root_resolved) for parent in resolved.parents)


def is_within_any(path: Path | str, roots: tuple[Path, ...] | list[Path]) -> bool:
    """判断 ``path`` 是否落在给定的任一根目录之内。"""
    return any(is_within(path, root) for root in roots)


def display_path(path: Path | str, workspace: Path | str) -> str:
    """把路径渲染成给人看的字符串：工作区内用相对路径，否则用绝对路径。

    判定结论里的"具体值"用它展示——工作区外的路径必须显示全貌，
    只显示 ``../..`` 之类的片段等于没给信息。
    """
    resolved = normalize(path)
    root = normalize(workspace)
    if is_within(resolved, root):
        try:
            return str(resolved.relative_to(root))
        except ValueError:  # pragma: no cover - is_within 已保证可相对化
            return str(resolved)
    return str(resolved)
