"""进程内权限判定器（ADR-0006 / ADR-0018）。

**判定是边界的入口**：输入"这次操作要碰什么"，输出 ``allow`` / ``deny`` / ``ask``
三者之一，外加一句人能读懂的理由。

三条硬纪律：

* **进程内**：判定不通过子进程、网络或插件机制（ADR-0006 的实测结论——
  用子进程跑判定钩子的 harness 在钩子崩溃后全部放行）；
* **同步纯函数 + 无 I/O**：规则在构造时读完，``decide()`` 不碰文件、不改全局状态。
  这让它可以被放进 ``asyncio.to_thread`` 里安全超时（D7），
  也让"判定自己坏了"的风险降到最低；
* **宪法层不受规则文件影响**：改规则文件永远救不回宪法层的 deny。

判定优先级（从高到低）::

    宪法层 deny  >  read-only 档位的写/执行  >  规则 deny  >  规则 allow
                  >  ask（越界可批准）  >  allow（边界内）

**规则 allow 排在 ask 之前**：用户写下 ``verdict = "allow"`` 就是"这条路径永远允许"，
不需要每次批准——这与"批准只对这一次有效"不冲突，因为规则是人写的策略，
不是模型点出来的授权。把它排在 ask 之后，规则 allow 就永远不会生效，
等于让用户以为配上了、实际没生效。

三档模式（``Boundary.mode``）在这里第一次生效：

* ``read-only``：写操作一律 deny；
* ``workspace-write``（默认）：工作区与会话临时目录内 allow，越界 ask；
* ``danger-full-access``：跳过路径判定，但**跳不过宪法层**。

**TOCTOU 已知局限**：判定与执行之间存在窗口，路径可能在判定通过后被换成符号链接。
第 1 级拦截消不掉这一点，本模块不假装能消掉。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from meteor.permission.paths import display_path, is_within, normalize
from meteor.permission.rules import RuleSet
from meteor.types import AccessAction, Boundary, PermissionVerdict, SandboxMode

__all__ = [
    "AccessRequest",
    "Decision",
    "PermissionEngine",
    "CONSTITUTIONAL_TARGETS",
]

#: 宪法层：即使人批准也不做（能力边界第三层）。
#: 硬编码在代码里——规则文件写什么都影响不了它。
#: 每项是 (匹配路径, 人可读的说明)。
CONSTITUTIONAL_TARGETS: tuple[tuple[Path, str], ...] = (
    (Path.home() / ".ssh", "SSH 私钥与配置"),
    (Path.home() / ".aws", "AWS 凭证"),
    (Path.home() / ".gnupg", "GPG 私钥"),
    (Path.home() / ".config" / "meteor" / "permissions.toml", "权限规则文件本身"),
    (Path.home() / ".config" / "meteor" / "config.toml", "harness 配置（含凭证）"),
    (Path.home() / ".netrc", "网络凭证"),
)


@dataclass(frozen=True)
class AccessRequest:
    """一次判定请求：这次操作要碰什么。

    ``paths`` / ``hosts`` 是**工具自己声明的原始值**——引擎负责规范化，
    工具不做判断（解耦地图 #4：安全在管道里，不在工具里）。
    """

    tool_name: str
    action: AccessAction
    paths: tuple[str, ...] = ()
    hosts: tuple[str, ...] = ()
    #: 无法静态解析操作意图（如 ``bash`` 的自由文本命令）。
    #: ``True`` 时路径维度不作判定，转由二段式显式授权处理（M3-7）。
    opaque: bool = False


@dataclass(frozen=True)
class Decision:
    """一次判定结论。``targets`` 是**被判定与被批准的具体值**，不是目录。"""

    verdict: PermissionVerdict
    reason: str
    targets: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Resolved:
    """规范化后的判定输入（内部使用）。"""

    tool_name: str
    action: AccessAction
    paths: tuple[Path, ...] = ()
    hosts: tuple[str, ...] = ()
    opaque: bool = False


@dataclass
class PermissionEngine:
    """进程内判定器。构造时读完规则，之后 ``decide()`` 不做任何 I/O。"""

    boundary: Boundary
    rules: RuleSet = field(default_factory=RuleSet)
    #: 边界内的额外根目录（会话临时目录等）；必须已在工作区之外。
    extra_roots: tuple[Path, ...] = ()
    #: 宪法层额外保护的目标（会话日志目录、harness 源码树等）；
    #: 由调用方在构造时传入，因为它们的位置取决于平台与会话身份。
    constitutional_extra: tuple[tuple[Path, str], ...] = ()

    @property
    def mode(self) -> SandboxMode:
        return self.boundary.mode

    def decide(self, request: AccessRequest) -> Decision:
        """对一次操作给出结论。**同步、纯函数、不做 I/O。**

        Raises:
            不抛异常——判定器自己出错由管道（M3-3）捕获并按"失效即拒绝"处理。
            这里只保证：给定输入就给出结论。
        """
        resolved = _Resolved(
            tool_name=request.tool_name,
            action=request.action,
            # **相对路径以工作区为基准**，不是以进程 cwd：工具参数里的 "a.py" 指的是
            # 工作区里的 a.py。按 cwd 解析会让边界内的文件被误判成越界，
            # 更糟的是 cwd 不同时边界形状会跟着变。
            paths=tuple(self._resolve_path(item) for item in request.paths),
            hosts=tuple(request.hosts),
            opaque=request.opaque,
        )

        # 1. 宪法层：最高优先级，规则文件与档位都救不回来。
        constitutional = self._check_constitutional(resolved)
        if constitutional is not None:
            return constitutional

        # 2. read-only 档位（ADR-0018 决定一）：
        #    - 写原语（write）一律 deny，不开放申请通道——"只读"是这一档的人设；
        #    - exec（含 bash）每条命令 ask，提示展示完整命令，由人判断它是否只读。
        #      第 1 级保证不了"只读"（rm 拦不住），deny 只是"更没用"不是"更安全"。
        if self.mode == "read-only" and resolved.action in ("write", "exec"):
            if resolved.action == "write":
                return Decision(
                    verdict="deny",
                    reason=(
                        "当前档位为 read-only，写操作被拒绝"
                        "（写原语在只读档位下不开放申请通道）。"
                    ),
                    targets=self._targets(resolved),
                )
            # exec：read-only 下每条命令都要人点头。
            return Decision(
                verdict="ask",
                reason=(
                    "当前档位为 read-only，每条命令都需要你确认它确实只读"
                    "（第 1 级拦不住 rm 这类命令，所以不假装能自动判定）。"
                ),
                targets=self._targets(resolved),
            )

        # 3. 无法静态解析的操作（bash 的自由文本命令等）：
        #    **边界内零打扰**——工作区内的命令直接放行，不问人。
        #    只有两种情况才需要人点头：
        #    a) 申请了越界的具体值（grant_paths / grant_hosts）——二段式显式授权；
        #    b) 目标路径不在边界内。
        #    （曾经的实现对所有档位的 bash 一律 ask——每跑一次 ls、跑一次测试都要
        #      人点头，边界内零打扰就破了，人也会形成"闭眼点允许"的习惯。）
        if resolved.opaque:
            outside = tuple(
                path for path in resolved.paths if not self._is_inside_boundary(path)
            )
            if not outside and not self._unlisted_hosts(resolved.hosts):
                return Decision(
                    verdict="allow",
                    reason="命令在边界内执行，不申请任何越界资源。",
                    targets=self._targets(resolved),
                )
            denied = self._first_rule_verdict(resolved, outside, "deny")
            if denied is not None:
                return denied
            remaining = tuple(
                path for path in outside if not self._rule_allows(resolved, path)
            )
            if not remaining and not self._unlisted_hosts(resolved.hosts):
                return Decision(
                    verdict="allow",
                    reason="申请的越界值已由权限规则显式允许。",
                    targets=self._targets(resolved),
                )
            return Decision(
                verdict="ask",
                reason=(
                    f"工具 {resolved.tool_name!r} 的命令申请了边界外的具体值，"
                    "需要一次性批准（批准的是这些值，不是这条命令本身）。"
                ),
                targets=tuple(str(p) for p in remaining) + self._unlisted_hosts(resolved.hosts),
            )

        # 4. 逐个路径判定；任何一个越界都让整次操作需要批准。
        #    （不部分放行——"批了 3 个忘了第 4 个"是审批最常见的失误。）
        outside = tuple(
            path for path in resolved.paths if not self._is_inside_boundary(path)
        )
        if outside:
            # 规则 deny 优先于 ask：用户明确禁止的东西不该靠批准绕过。
            denied = self._first_rule_verdict(resolved, outside, "deny")
            if denied is not None:
                return denied
            # 规则 allow：用户显式写了"永远允许"的路径不需要每次批准。
            remaining = tuple(
                path for path in outside if not self._rule_allows(resolved, path)
            )
            if remaining:
                return Decision(
                    verdict="ask",
                    reason=(
                        "路径 "
                        + "、".join(
                            display_path(path, self.boundary.workspace)
                            for path in remaining
                        )
                        + " 在工作区与会话临时目录之外，需要一次性批准这些具体值。"
                    ),
                    targets=tuple(str(path) for path in remaining),
                )
            return Decision(
                verdict="allow",
                reason="越界路径已由权限规则显式允许。",
                targets=self._targets(resolved),
            )

        # 5. 规则 deny（边界内也可能被显式禁止）。
        denied = self._first_rule_verdict(resolved, resolved.paths, "deny")
        if denied is not None:
            return denied

        # 6. 网络：只允许边界声明的白名单主机。
        if resolved.hosts and not self._hosts_allowed(resolved.hosts):
            return Decision(
                verdict="ask",
                reason="主机 " + "、".join(resolved.hosts) + " 不在 allowed_hosts 白名单内。",
                targets=resolved.hosts,
            )

        # 7. 边界内：完全信任，零询问。
        return Decision(
            verdict="allow",
            reason="操作落在边界内（工作区或会话临时目录）。",
            targets=self._targets(resolved),
        )

    # -- 内部 -------------------------------------------------------------- #

    def _resolve_path(self, raw: str) -> Path:
        """把工具传来的路径解析成绝对路径：相对路径以工作区为基准。"""
        candidate = Path(raw).expanduser()
        if candidate.is_absolute():
            return normalize(candidate)
        return normalize(self.boundary.workspace / candidate)

    def _targets(self, resolved: _Resolved) -> tuple[str, ...]:
        """规范化后的具体值（路径 + 主机），供记账与审批提示展示。"""
        return tuple(str(path) for path in resolved.paths) + resolved.hosts

    def _inside_roots(self) -> tuple[Path, ...]:
        return (normalize(self.boundary.workspace),) + tuple(
            normalize(root) for root in self.extra_roots
        )

    def _is_inside_boundary(self, path: Path) -> bool:
        """路径是否在边界内。``danger-full-access`` 下恒为真（但宪法层已在前面拦过）。"""
        if self.mode == "danger-full-access":
            return True
        return any(is_within(path, root) for root in self._inside_roots())

    def _constitutional_targets(self) -> tuple[tuple[Path, str], ...]:
        return CONSTITUTIONAL_TARGETS + tuple(self.constitutional_extra)

    def _check_constitutional(self, resolved: _Resolved) -> Decision | None:
        """宪法层判定：命中即 deny，且理由写明"即使批准也不做"。"""
        for path in resolved.paths:
            for protected, description in self._constitutional_targets():
                if is_within(path, protected):
                    return Decision(
                        verdict="deny",
                        reason=(
                            f"{display_path(path, self.boundary.workspace)} 属于宪法层"
                            f"（{description}）——即使你申请授权也不会放行。"
                        ),
                        targets=(str(path),),
                    )
        return None

    def _first_rule_verdict(
        self, resolved: _Resolved, paths: tuple[Path, ...], verdict: PermissionVerdict
    ) -> Decision | None:
        """返回第一条匹配且结论为 ``verdict`` 的规则所产生的 ``Decision``。"""
        for path in paths:
            rule = self.rules.first_match(resolved.tool_name, resolved.action, path)
            if rule is not None and rule.verdict == verdict:
                return Decision(
                    verdict=verdict,
                    reason=(
                        f"规则（tool={rule.tool!r} action={rule.action!r} "
                        f"prefix={str(rule.prefix)!r}）判定 {verdict}。"
                    ),
                    targets=(str(path),),
                )
        return None

    def _rule_allows(self, resolved: _Resolved, path: Path) -> bool:
        """是否有规则显式允许这条路径。"""
        rule = self.rules.first_match(resolved.tool_name, resolved.action, path)
        return rule is not None and rule.verdict == "allow"

    def _unlisted_hosts(self, hosts: tuple[str, ...]) -> tuple[str, ...]:
        """不在 ``allowed_hosts`` 白名单里的主机。

        **诚实说明**：这只约束"模型申请了什么"，不阻止子进程实际连出去——
        真正拦住连接要等 M6 的操作系统沙箱。
        """
        allowed = tuple(self.boundary.allowed_hosts)
        return tuple(host for host in hosts if host not in allowed)

    def _hosts_allowed(self, hosts: tuple[str, ...]) -> bool:
        """主机是否在边界声明的白名单内。

        **诚实说明**：这只约束"模型申请了什么"，不阻止子进程实际连出去——
        真正拦住连接要等 M6 的操作系统沙箱。
        """
        allowed = tuple(self.boundary.allowed_hosts)
        return all(host in allowed for host in hosts)
