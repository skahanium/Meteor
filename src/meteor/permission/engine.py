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

* ``read-only``：写操作一律 deny；``exec`` 在**只读由操作系统强制**时 allow
  （M6-5，``readonly_enforced``），否则每条命令 ask；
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
    (Path.home() / ".config" / "meteor" / "keys.toml", "API Key 与配置档案"),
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
    #: **只读根**（M6-8）：边界内可读、**不可写**——技能目录就是这一类。
    #: 落在其中的路径算"边界内"（读零打扰），但写与"申请授权去写"一律 deny，
    #: 且**所有档位**下都 deny（``danger-full-access`` 也拦，规则文件与人批准都救不回来）——
    #: 模型能改技能就等于能改自己下一轮拿到的说明书。
    #: 它**不**进沙箱的可写根（管道只把 ``extra_roots`` 交给 ``policy_for``）。
    readonly_roots: tuple[Path, ...] = ()
    #: 只读是否由**操作系统**强制（M6-5）。只在第 2 级沙箱**实际生效**时为真——
    #: 由装配处按 ``SandboxStatus.level`` 传入；判定器不导入 ``sandbox/``（依赖方向）。
    #: ``False``（默认 / 降级）时 ``read-only`` 下的 ``exec`` 仍然是 ask：
    #: **降级不能放宽判定**，这是本字段存在的全部理由。
    readonly_enforced: bool = False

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

        # 1b. 只读根（M6-8）：边界内可读、**不可写**。技能目录落在工作区之外，
        #     写它等于让模型自造技能（自我提权），所以这一条在**所有档位**下都 deny，
        #     规则文件与人批准都救不回来——放在档位与规则之前。
        if resolved.action in ("write", "exec"):
            readonly_hit = self._first_readonly_root(resolved)
            if readonly_hit is not None:
                return Decision(
                    verdict="deny",
                    reason=(
                        f"{readonly_hit} 位于只读根（技能目录）之内——"
                        "技能只能由人在工作区之外维护，模型不能写、也不能申请授权去写。"
                    ),
                    targets=(str(readonly_hit),),
                )

        # 1b-2. Git 元数据（M7 审查补）：工作区里任何一级 ``.git`` 都不可写——包括
        #     工程档 worktree 里那个 ``.git`` **指针文件**。把它改写成主仓库的 ``.git``，
        #     harness 之后在 worktree 里跑的 ``git add -N`` 就会把意图添加写进**主仓库的
        #     索引**：主工作区从此显示为脏、后续工程档委派全部被拒，而沙箱本应禁止这次写。
        #     与只读根同款：所有档位 deny，规则文件与人批准都救不回来。
        if resolved.action in ("write", "exec"):
            git_hit = next((path for path in resolved.paths if ".git" in path.parts), None)
            if git_hit is not None:
                return Decision(
                    verdict="deny",
                    reason=(
                        f"{display_path(git_hit, self.boundary.workspace)} 属于 Git 元数据（.git）——"
                        "版本库元数据不可写，改写它等于改写判定所依赖的仓库状态；"
                        "即使你申请授权也不会放行。"
                    ),
                    targets=(str(git_hit),),
                )

        # 1c. 写收窄（M7-7）：默认档写隔离下子智能体只能写自己的私有目录
        #     （``Boundary.write_root``），读工作区照旧。主工作区在此引擎看来只读：
        #     写原语与申请写主工作区的 grant 都 deny（不是 ask），规则文件与批准都救不回来。
        if resolved.action == "write" and resolved.paths:
            write_root = self._write_root()
            if write_root is not None:
                outside_write = tuple(
                    path for path in resolved.paths if not is_within(path, write_root)
                )
                if outside_write:
                    return Decision(
                        verdict="deny",
                        reason=(
                            f"写隔离（{self._isolation_label()}）：当前智能体只能写 "
                            f"{display_path(write_root, self.boundary.workspace)}；"
                            "其余路径不可写（产物由父智能体审查后合并）。"
                        ),
                        targets=tuple(str(path) for path in outside_write),
                    )

        # 2. read-only 档位（ADR-0018 决定一）：
        #    - 写原语（write）一律 deny，不开放申请通道——"只读"是这一档的人设；
        #    - exec（含 bash）：**只读由操作系统强制时 allow**（M6-5，兑现 ADR-0018 的
        #      推翻条件）——沙箱把可写根收成空，写操作在内核层被拒绝，判定不再需要
        #      逐条兜底。降级时退回 ask：第 1 级保证不了"只读"（rm 拦不住），
        #      deny 只是"更没用"不是"更安全"，所以每条命令都要人点头。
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
            if self.readonly_enforced:
                # 获批的 grant_paths 在只读档位下**不会**变成可写根
                # （``sandbox/policy.py`` 只在 workspace-write 下放行获批值），
                # 所以这里的 allow 不等于放行任何写。
                return Decision(
                    verdict="allow",
                    reason=(
                        "当前档位为 read-only，只读由操作系统沙箱强制——"
                        "命令照常执行，写操作会被操作系统拒绝。"
                    ),
                    targets=self._targets(resolved),
                )
            # exec：降级时每条命令都要人点头。
            return Decision(
                verdict="ask",
                reason=(
                    "当前档位为 read-only，且没有生效的操作系统沙箱，"
                    "每条命令都需要你确认它确实只读"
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
                if resolved.action != "exec":
                    # 只有 bash 这种"明知是执行命令、且会被沙箱包住"的 opaque 工具能凭
                    # "没申请越界资源"放行。**连动作类型都不知道**的 opaque 工具
                    # （MCP 工具默认、未声明 access 的工具）不能凭"没申请"就当边界内——
                    # 判定连它是读是写都不知道。默认 ask，交给人（M6-12）。
                    return Decision(
                        verdict="ask",
                        reason=(
                            f"工具 {resolved.tool_name!r} 没有声明它要碰什么"
                            "（opaque，无法静态解析操作意图），不能凭“没申请越界资源”放行——"
                            "它可能读写任何路径。需要一次性批准；要免批请给它声明路径参数"
                            "（配置里映射 path_args）——没有路径声明的 opaque 工具，规则也够不着它。"
                        ),
                        targets=self._targets(resolved),
                    )
                if (
                    self._write_root() is not None
                    and self.mode != "read-only"
                    and not self.readonly_enforced
                ):
                    # 写隔离（M7-7）：`bash` 是黑盒，没有生效的第 2 级沙箱时
                    # 判定拦不住它写主工作区。降级不能放宽判定——退回逐条 ask，
                    # 让人确认这条命令不会写主工作区（第 2 级生效时由操作系统强制）。
                    return Decision(
                        verdict="ask",
                        reason=(
                            "当前智能体启用了写隔离（只能写自己的隔离目录），但操作系统沙箱"
                            "没有生效——`bash` 是黑盒，判定无法确认它不会写主工作区，"
                            "每条命令都需要你确认（第 2 级沙箱生效时由操作系统强制只写隔离目录）。"
                        ),
                        targets=self._targets(resolved),
                    )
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

    # -- 派生（M7-4）：子引擎继承父引擎的一切，只允许收窄 ------------------------ #

    def derive_child(
        self,
        *,
        boundary: Boundary,
        extra_roots: tuple[Path, ...] = (),
        readonly_roots: tuple[Path, ...] = (),
        readonly_enforced: bool | None = None,
    ) -> PermissionEngine:
        """从父引擎派生一个子引擎（M7-4）：**逐项继承，只收窄边界**。

        * 继承 ``rules`` / ``constitutional_extra`` / ``constitutional_extra`` 的每一项；
        * ``extra_roots`` 与 ``readonly_roots`` 只能**追加**（追加 = 更保守：更多路径被拦 /
          只读根更多）；**不能**去掉父的根（去掉只读根 = 放宽写权限）；
        * ``readonly_enforced`` 缺省沿用父的值；显式给 ``True`` 才可能变更——降级方向
          只能是"从 True 到 False"，**永远不会**从 False 升到 True（没有第 2 级沙箱就不能
          声称只读被操作系统强制）；
        * ``boundary`` 必须满足 ``narrow_boundary(parent.boundary, boundary)``——更宽直接
          ``BoundaryWidenError``（不是"允许但记警告"）。

        子引擎不认识父引擎的运行期状态（无 I/O、纯数据），所以"派生"就是造一个新实例。
        """
        from meteor.permission.boundary import narrow_boundary

        narrowed = narrow_boundary(self.boundary, boundary)
        parent_extra = tuple(self.extra_roots)
        combined_extra = parent_extra + tuple(extra_roots)
        parent_readonly = tuple(self.readonly_roots)
        combined_readonly = parent_readonly + tuple(readonly_roots)
        enforced = self.readonly_enforced if readonly_enforced is None else readonly_enforced
        if enforced and not self.readonly_enforced:
            raise ValueError(
                "派生引擎不能把 readonly_enforced 从 False 升到 True——"
                + "没有生效的第 2 级沙箱时不能声称只读由操作系统强制（降级不能放宽判定）。"
            )
        return PermissionEngine(
            boundary=narrowed,
            rules=self.rules,
            extra_roots=combined_extra,
            constitutional_extra=self.constitutional_extra,
            readonly_roots=combined_readonly,
            readonly_enforced=enforced,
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
        roots = [
            normalize(self.boundary.workspace),
            *(normalize(root) for root in self.extra_roots),
            *(normalize(root) for root in self.readonly_roots),
        ]
        write_root = self._write_root()
        if write_root is not None:
            roots.append(write_root)
        return tuple(roots)

    def _write_root(self) -> Path | None:
        """当前的写收窄根（M7-7/M7-8）：``Boundary.write_root`` 规范化后的值。"""
        if self.boundary.write_root is None:
            return None
        return normalize(self.boundary.write_root)

    def _isolation_label(self) -> str:
        if self.boundary.write_isolation == "git-worktree":
            return "工程档 worktree"
        return "默认档私有目录"

    def _first_readonly_root(self, resolved: _Resolved) -> Path | None:
        """本次操作有没有碰到只读根里的路径（写与申请授权去写都要 deny）。"""
        for path in resolved.paths:
            if any(is_within(path, root) for root in self.readonly_roots):
                return path
        return None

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

        **诚实说明**：这只约束"模型申请了什么"，不阻止子进程实际连出去。
        真正拦住连接靠第 2 级操作系统沙箱（`sandbox/`，M6-3 起在 macOS Seatbelt
        上生效；降级到第 1 级时仍然拦不住）。本模块不导入 `sandbox/`——
        判定只管"该不该做"，沙箱管"实际能碰什么"。
        """
        allowed = tuple(self.boundary.allowed_hosts)
        return tuple(host for host in hosts if host not in allowed)

    def _hosts_allowed(self, hosts: tuple[str, ...]) -> bool:
        """主机是否在边界声明的白名单内。

        **诚实说明**：这只约束"模型申请了什么"，不阻止子进程实际连出去。
        真正拦住连接靠第 2 级操作系统沙箱（`sandbox/`，M6-3 起在 macOS Seatbelt
        上生效；降级到第 1 级时仍然拦不住）。本模块不导入 `sandbox/`——
        判定只管"该不该做"，沙箱管"实际能碰什么"。
        """
        allowed = tuple(self.boundary.allowed_hosts)
        return all(host in allowed for host in hosts)
