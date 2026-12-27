"""从判定结论生成沙箱策略（M6-3）。

**规则来自判定，不来自工具自报**——判定管"这次操作该不该做"，
沙箱管"这个进程实际上能碰什么"（能力边界第二节）。让工具说"我要读哪些路径"
等于让模型自报边界，所以策略生成只吃判定结论与 ``Boundary``。

**不做第二次路径解析**（M3 修过的 TOCTOU 同源）：``granted_paths`` 必须是判定器
已经规范化过的值（``Decision.targets`` 里路径那一段）。策略生成只对**根**
（工作区、spill 目录、宪法层目标）做 ``normalize()``——那些是配置，不是被判定的值。

**档位在这里第一次影响沙箱**（M6-5 的 read-only 语义靠它）：

* ``read-only``：不给任何可写根——操作系统强制只读；
* ``workspace-write``：工作区 + 会话 spill 目录 + 本次获批的具体路径；
* ``danger-full-access``：可写根是 ``/``，但宪法层仍然显式 deny。
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from meteor.permission.engine import CONSTITUTIONAL_TARGETS
from meteor.permission.paths import is_within, normalize
from meteor.types import Boundary, SandboxPolicy

__all__ = ["USER_TEMP_ROOT", "constitutional_roots", "policy_for"]

#: macOS 的 per-user 临时目录根。M6-1 实测：不放行它，``python3`` / ``git`` 会在
#: stderr 打 ``confstr() failed ... DARWIN_USER_TEMP_DIR``（exit 仍是 0），
#: 而 ``bash`` 把 stderr 合并进工具输出——警告会污染模型看到的结果。
#: ``os.confstr("CS_DARWIN_USER_TEMP_DIR")`` 在本机 Python 里不可用，
#: 拿不到更精确的那一层目录，所以放行整棵 ``/private/var/folders``
#: （各用户的临时目录权限是 0700，跨用户读不到）。
USER_TEMP_ROOT = Path("/private/var/folders")

#: "本机地址"的主机名——Seatbelt 的网络过滤器**只接受 ``*`` 或 ``localhost``**
#: （实测具体 IP / 主机名会报 ``host must be * or localhost``）。
#:
#: **M6-5 实测 ``localhost`` 的含义比"回环"宽**：它放行本机**所有网卡**上的地址——
#: ``127.0.0.1`` 与本机 LAN IP（如 ``192.168.1.x``）都能连，远端主机仍然被拒绝。
#: 所以这里叫"本机地址"而不是"回环"：批 ``localhost`` 不等于只批 ``127.0.0.1``。
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})


def constitutional_roots(
    extra: Sequence[tuple[Path, str]] = (),
) -> tuple[Path, ...]:
    """宪法层目标（硬编码那批 + 引擎额外保护的那批），全部规范化。

    引擎的 ``constitutional_extra`` 形如 ``(路径, 说明)``；会话日志目录与
    写前快照目录就是从那里来的（M5-8），沙箱必须同样看不见它们。
    """
    roots = [normalize(path) for path, _ in CONSTITUTIONAL_TARGETS]
    roots.extend(normalize(path) for path, _ in extra)
    return tuple(roots)


def policy_for(
    boundary: Boundary,
    *,
    granted_paths: Sequence[str] = (),
    granted_hosts: Sequence[str] = (),
    extra_roots: Sequence[Path] = (),
    constitutional_extra: Sequence[tuple[Path, str]] = (),
) -> SandboxPolicy:
    """由判定结论 + ``Boundary`` 生成一次子进程沙箱策略。

    Args:
        boundary: 智能体的能力边界（档位与工作区从这里来）。
        granted_paths: **本次调用获批的具体路径**，必须是判定器规范化过的值。
        granted_hosts: 本次调用获批的具体主机。
        extra_roots: 边界内、工作区之外的额外根（``PermissionEngine.extra_roots``：
            会话 spill 目录 ``<state_dir>/tmp/<session_id>`` 等）。直接取判定器那一份，
            判定与沙箱不各算各的。
        constitutional_extra: 引擎额外保护的宪法层目标（会话日志、快照目录）。

    Returns:
        ``SandboxPolicy``——纯数据，渲染成什么 profile 由提供者决定。
    """
    workspace = normalize(boundary.workspace)
    denied = constitutional_roots(constitutional_extra)
    inside_extra = tuple(normalize(root) for root in extra_roots)

    writable: list[Path] = []
    write_root = normalize(boundary.write_root) if boundary.write_root is not None else None
    if boundary.mode == "read-only":
        # read-only：可写根为空——"只读"由操作系统强制，不再靠判定兜底。
        pass
    elif write_root is not None:
        # M7-7 默认档写隔离：只要给了写收窄，子进程**只能写私有目录**
        # （与判定器的写收窄一致）——即使档位是 workspace-write 或 danger-full-access，
        # 也不给工作区、会话临时目录与获批路径的可写根，`bash` 同样写不了主工作区。
        writable.append(write_root)
        # 用户临时根保留给解释器 / git 等进程自身的临时文件（与 M6-1 同因）。
        # 但工作区恰好落在临时根里时（例如临时目录里的项目）不能放行它——
        # 否则 `subpath /private/var/folders` 会把主工作区一并变成可写。
        if not is_within(workspace, USER_TEMP_ROOT):
            writable.append(USER_TEMP_ROOT)
    elif boundary.mode == "danger-full-access":
        # 不限制工作区读写；宪法层仍然靠下面的 deny 兜住。
        writable.append(Path("/"))
    elif boundary.mode == "workspace-write":
        writable.append(workspace)
        writable.extend(inside_extra)
        writable.append(USER_TEMP_ROOT)
        # 获批的具体路径进可写根——批准的是"这个值"，命令可能读它也可能写它。
        # read-only 档位不给可写根，所以这里只在 workspace-write 下放。
        for item in granted_paths:
            path = Path(item)
            # 防御纵深：宪法层目标即使出现在获批值里也必须剔除
            # （判定器本该已经拒绝，这里再挡一次，避免策略自相矛盾）。
            if any(is_within(path, root) for root in denied):
                continue
            writable.append(path)

    readable: list[Path] = [workspace, *inside_extra]
    if write_root is not None:
        readable.append(write_root)
    readable.extend(Path(item) for item in granted_paths)

    hosts = tuple(boundary.allowed_hosts) + tuple(granted_hosts)

    return SandboxPolicy(
        readable_roots=tuple(readable),
        writable_roots=tuple(writable),
        denied_roots=denied,
        allowed_hosts=hosts,
        allow_process_exec=True,
    )


def _is_local(host: str) -> bool:
    return host.strip().lower() in _LOCAL_HOSTS


def classify_hosts(hosts: Sequence[str]) -> tuple[bool, bool]:
    """把主机列表分成"只放行本机地址"与"必须放行全部出站"两类。

    返回 ``(需要本机地址, 需要全部出站)``。

    Seatbelt 的网络过滤器只认 ``*`` 与 ``localhost``——**具体主机名或 IP 会被
    profile 解析直接拒绝**。所以"批准 ``pypi.org``"在沙箱层只能落成
    "放行全部出站"，比批准的具体值粗。这是本级沙箱的真实局限，
    调用方必须如实告知（见 ADR-0022 的局限一节）。
    """
    need_local = False
    need_all = False
    for host in hosts:
        if _is_local(host):
            need_local = True
        else:
            need_all = True
    return need_local, need_all
