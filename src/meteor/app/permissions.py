"""把判定器与审批器装到句柄上（M3-4 装配）。

句柄的构造点有五处（新建 / 恢复 / 分叉 / 内存入口 / 分叉视图），给每处都加
``engine`` / ``approver`` 参数会让签名越长越乱。这里统一成**构造后装配**：
句柄造好之后调一次 ``wire_permissions()``。

三条纪律：

* **默认 ``DenyAllApprover``**：``--json``、无 TTY、CI 一律不弹窗——
  ``ask`` 立即拒绝，模型收到可读说明后换做法；
* **审批器按前端选**（M7-12 起 TUI 取代 REPL）：``-p`` 单次任务模式显式装 ``TerminalApprover``
  （能监听取消，Ctrl-C 不会卡在输入上）；TUI 装 ``app/tui/approver.py`` 的队列式 ``QueueApprover``；
* **``engine`` 默认总是装**：M3-3 的过渡态（``engine is None``）到此结束，
  真实会话从此启用判定。
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from meteor.agent.handle import AgentHandle
from meteor.credentials import default_keys_path
from meteor.permission import PermissionEngine, RuleSet, load_rules
from meteor.permission.approval import Approver, DenyAllApprover
from meteor.session import SessionInfo
from meteor.types import AgentSpec, Boundary, SandboxMode

__all__ = [
    "wire_permissions",
    "wire_child_permissions",
    "PERMISSION_MODES",
    "PERMISSION_MODE_HELP",
]

#: 三档模式（与 ``types.SandboxMode`` 一致），CLI 用它覆盖边界档位。
PERMISSION_MODES = ("read-only", "workspace-write", "danger-full-access")
PERMISSION_MODE_HELP = (
    "能力边界档位：read-only（写一律拒绝、bash 每条命令需批准）、"
    "workspace-write（默认，边界内零打扰）、danger-full-access（跳过路径判定，"
    "但宪法层仍然拒绝）"
)


def _readonly_enforced(sandbox: Any) -> bool:
    """只读是否由第 2 级及以上的强制者保证——**拿不到级别就按第 1 级**（保守）。

    ``agent.sandbox`` 声明为 ``Any``（句柄不反向依赖 ``sandbox/``），级别可能是
    ``None`` / 字符串 / 测试塞进来的任意对象：任何拿不准的情况都退回"逐条 ask"，
    绝不因为一次 ``>=`` 比较抛异常而把保守默认变成装配期崩溃。
    """
    level = getattr(sandbox, "level", 1)
    return isinstance(level, int) and not isinstance(level, bool) and level >= 2


def wire_permissions(
    agent: AgentHandle,
    *,
    workspace: Path | None = None,
    mode: SandboxMode | None = None,
    rules_path: Path | None = None,
    approver: Approver | None = None,
    session: SessionInfo | None = None,
    readonly_roots: Sequence[Path] = (),
) -> tuple[list[str], list[str]]:
    """给句柄装上判定器与审批器。

    Args:
        agent: 刚构造好的句柄。
        workspace: 工作区；缺省用 ``agent.spec.boundary.workspace``。
        mode: 覆盖边界档位（CLI ``--permission-mode``）；``None`` 保留句柄原有档位。
        rules_path: 规则文件路径；缺省用 ``~/.config/meteor/permissions.toml``。
        approver: 审批回答者；缺省 ``DenyAllApprover``（永不等待，一律拒绝）。
        session: 会话身份；提供时把会话日志目录与写前快照目录加入宪法层
            （M5-8：``danger-full-access`` 下也不可读写，规则 allow 也救不回）。
        readonly_roots: **只读根**（M6-8 的技能目录）：边界内可读、**写一律 deny**
            （所有档位下都拦，规则 allow 与人批准都救不回来）。

    Note:
        本函数读 ``agent.sandbox`` 决定 ``read-only`` 是否由操作系统强制（M6-5）。
        **调用方应先 ``wire_sandbox(agent)``**；顺序反了只会得到保守的 ask
        （``readonly_enforced=False``），不会放宽判定。

    Returns:
        ``(warnings, errors)``：规则文件的警告（如"这条规则事实上关掉了边界"）
        与无法加载规则时的错误。**规则加载失败不阻止启动**——
        判定会按"无规则"运行，但宪法层与默认边界仍然生效，错误必须告知用户。
    """
    ws = workspace if workspace is not None else agent.spec.boundary.workspace

    errors: list[str] = []
    warnings: list[str] = []
    rules = RuleSet()
    try:
        rules = load_rules(path=rules_path, workspace=ws)
        warnings.extend(rules.warnings)
    except Exception as exc:
        # 规则文件坏了不能让整个会话起不来：无规则时默认边界仍然生效，
        # 但必须把错误告诉用户（静默忽略等于让他以为规则生效了）。
        errors.append(f"权限规则未加载（{type(exc).__name__}：{exc}）；当前按无规则运行。")

    boundary = agent.spec.boundary
    if mode is not None:
        boundary = Boundary(
            workspace=ws,
            mode=mode,
            write_isolation=boundary.write_isolation,
            allowed_hosts=boundary.allowed_hosts,
            write_root=boundary.write_root,
        )
        agent.spec = _replace_boundary(agent.spec, boundary)

    # 会话私有临时目录（完整工具输出落盘位置）在能力边界内：
    # 否则模型想读"完整输出在哪"时会被判定越界、需要人批准，边界内零打扰又破了。
    extra_list: list[Path] = []
    if agent.full_output_dir is not None:
        extra_list.append(agent.full_output_dir)
    if session is not None and session.temp_dir not in extra_list:
        # 即使某个调用方没把 full_output_dir 接到会话临时目录，只要传了 session，
        # spill 目录也应算边界内（ADR-0018 的约定不依赖调用方记得设置）。
        extra_list.append(session.temp_dir)
    # 宪法层（M5-8）：会话日志目录 + 写前快照目录。位置取决于会话身份，只能在
    # 装配时传入；判定顺序里宪法层在档位与规则之前，所以 danger-full-access 也拦。
    # ADR-0027：配置档案文件（可能含回退的明文 API Key）也进宪法层——实际路径
    # 可能被 METEOR_KEYS_PATH 改到别处，所以每次装配都按实际路径追加；派生给
    # 子智能体的引擎会继承它，沙箱策略也读 engine.constitutional_extra 同步拒绝。
    constitutional_extra: list[tuple[Path, str]] = []
    if session is not None:
        constitutional_extra.append((session.path, "会话日志"))
        constitutional_extra.append((session.snapshot_dir, "写前快照"))
    constitutional_extra.append((default_keys_path(), "API Key 配置档案"))
    agent.engine = PermissionEngine(
        boundary=boundary,
        rules=rules,
        extra_roots=tuple(extra_list),
        constitutional_extra=tuple(constitutional_extra),
        # M6-5：只读是否由操作系统强制。**只在第 2 级及以上实际生效时为真**——
        # 沙箱未接线 / 探测失败时保持 False，read-only 下 bash 仍然是 ask
        # （降级不能放宽判定）。接线顺序反了也只会退回保守的 ask，不会放宽。
        # M7-14：第 3 级（隔离环境）比第 2 级更强，判定口径相同（">= 2"）。
        readonly_enforced=_readonly_enforced(agent.sandbox),
        readonly_roots=tuple(readonly_roots),
    )
    # ``approver`` 由 run_agent 构造 ToolContext 时读取；默认永不等待、一律拒绝。
    agent.approver = approver if approver is not None else DenyAllApprover()
    return warnings, errors


def wire_child_permissions(
    agent: AgentHandle,
    *,
    parent_engine: PermissionEngine,
    boundary: Boundary | None = None,
    extra_roots: Sequence[Path] = (),
    readonly_roots: Sequence[Path] = (),
) -> None:
    """给子智能体从**父引擎派生**判定器（M7-4 / ADR-0023）。

    只收窄：继承父的规则 / 额外根 / 宪法层 / 只读根，再追加自己的
    ``extra_roots`` / ``readonly_roots``（只能追加，不能去掉父的）；
    边界必须是父边界的子集（``BoundaryWidenError``）；``readonly_enforced``
    只能是父的降级（True→False），**永远不会**从 False 升到 True
    （沙箱降级时子判定不能比父更宽）。

    ``wire_permissions`` 仍是"新根句柄"的入口；这个给"树里的子节点"用——
    调用方通常不直接调它，而是走 ``app/inheritance.spawn_inherited_child``。
    """
    effective = boundary if boundary is not None else agent.spec.boundary
    agent.engine = parent_engine.derive_child(
        boundary=effective,
        extra_roots=tuple(extra_roots),
        readonly_roots=tuple(readonly_roots),
    )


def _replace_boundary(spec: AgentSpec, boundary: Boundary) -> AgentSpec:
    """返回换了边界的规格副本（``AgentSpec`` 是 frozen dataclass）。"""
    from dataclasses import replace

    return replace(spec, boundary=boundary)
